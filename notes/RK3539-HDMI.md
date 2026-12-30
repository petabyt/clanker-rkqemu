# RK3539 HDMI bring-up: tests so far

## RAM-only Tiny Core desktop and fast transfer (2026-12-07)

The RK3539 stick booted the source-built Rockchip U-Boot display path under
vendor BL31 and OP-TEE BL32, followed by the RAM-loaded Tiny Core FIT. With
the original legacy transfer, USB logs showed `INIT-OK`, `X-OK` and
`DESKTOP-OK`; Daniel reported a working desktop on the connected HDMI display.
This used normal HPD and the sink's EDID, without a forced mode. The U-Boot
FIT handoff previously faulted because `bootm_disable_interrupts()` passed an
unset `devtype` to `strcmp()`; the source build now checks for null and the
RAM boot explicitly unsets `devtype`.

The null-fixed bundle passed the full QEMU gate before the physical attempt:
USB U-Boot banner, desktop and HDMI screenshot, 41 keepalives over 40.4 guest
seconds, quiet checked storage MMIO and EP0 reset. The hardware run reused
the hash-verified bundle and original rig without rerunning that gate. The
U-Boot SHA256 was
`4659758ed45a16a3de551a3bddd9a57e85b61386aa59f7de0faf8958ad1652ca`;
the Linux FIT SHA256 was
`dccbf0cd35fd7f1f7991273ec61a85a48d8f71d6fb706603051678b3fe06e20a`.
Uploads and full readback were verified before the EL3 handoff. At the user's
request, the retained USB service reset the running stick to MaskROM, verified
by re-enumeration as `2207:351b`.

An experimental RK3588-style bulk-v2 upload plus new bulk-readback extension
was then tried physically at the user's request without a full QEMU boot
gate. The initial CRC-enabled attempt rejected the PMU image with `BAD_CRC`.
With CRC temporarily disabled, bulk readback first differed at offset 7168.
CPU EP0 reads and USB DMA reads showed different contents at the same PMU SRAM
addresses: the CPU saw incorrect bytes in the directly DMA-written beginning,
while the CPU-copied tail appeared correct to the CPU but not to DMA. The
underlying hardware mapping or coherency mechanism is not established.

The subsequent diagnostic rig stages PMU-window transfers in both directions
through the existing 512-byte DMA buffer and copies them with the CPU; DRAM
transfers remain direct DMA. With upload CRC **disabled**, every transferred
region passed full byte-for-byte readback, including the PMU image, and Daniel
reported Linux booted. The 40,206,776-byte FIT uploaded in 0.967 s
(41.58 MB/s) and read back in 0.971 s (41.41 MB/s), versus 39.616 s and
39.490 s respectively on the legacy path (approximately 1.02 MB/s each).
The retained USB reset again returned the stick to confirmed MaskROM. The
logging host exited with a USB error upon this requested disconnect, not a
demonstrated boot failure.

The new bulk endpoint and transfer protocol are **validated on the stick
with upload CRC disabled and full byte-for-byte USB readback**. The staged
fast variant has not passed a full QEMU boot gate or a physical CRC-enabled
test; the successful fast run does not establish CRC operation.
The first fast-protocol QEMU tests covered a 66,000-byte transfer with full
readback and rejection cases, using an earlier rig. All physical runs were
RAM-only; checked storage MMIO was quiet in QEMU, but physical storage
isolation was not independently verified. No UART interaction or OTP
programming was used.

## Working U-Boot QP/PHY hybrid with rk VOP2: physical black

The `--rk-vop` transplant replaces U-Boot's HDMI VP0 register programming
with the actual rk VOP2 code and its 640x360 scaler. It keeps U-Boot's
clock framework, native HPD/EDID, logo buffer, and the previously visible
hybrid's QP and PHY paths. Two VOP MMIO structs needed natural alignment:
the first strict-alignment U-Boot build emitted byte accesses and aborted
in QEMU. Field offsets and sizes were checked unchanged after alignment.

The corrected exact bundle passed QEMU, including the VOP-only swap,
1920x1080 green/red output, USB, checked storage MMIO and emulated recovery.
The physical retry reused that pass after checking the artifact hashes,
verified RAM uploads and returned the complete USB snapshot. The user saw
black; sink lock was not reported. Compared to the visible hybrid, the
snapshot differs only in VP0 DSP_CTRL (`0006000f` versus `0026000f`) and
the live VP0 status sample. Framebuffer address/dimensions, sampled HDMI
input timing, QP clock status and PHY readbacks match. The transplant is
sufficient to lose visible output in the working hybrid; this does not
identify a particular VOP register or prove it is the only standalone issue.
Do not infer causality from the gamma-access bit or toggle it in isolation.

The follow-up `--rk-vop-plane` candidate retains U-Boot's native VOP2
preinit, HDMI interface and clock setup, mixer, post-processing, and commit
and standby sequence. It only substitutes `rk`'s ESmart0 window and scaler
writes at the native primary-plane programming site. U-Boot's native VP0
post commit remains in place; the full transplant's additional ESmart0
window commit is not part of the plane-only hook. No USB firmware or transfer
protocol change is included in this comparison.

The first plane-only QEMU attempt reached native HDMI setup and entered the
snapshot payload, but timed out waiting for USB recovery. The payload's
linked SRAM USB-service address (`0xfafe4574`) did not match the legacy rig
rebuilt by the gate (`0xfafe4538`). The retry relinks only `recovery.bin`
against that rig; U-Boot, logo, and security replay are byte-identical.

The relinked bundle passed QEMU, including the native VP0 commit with the
`rk` plane writes, a clean 1080p red/green image, USB recovery, and checked
storage MMIO. The Pi run reused that gate and returned a complete physical
USB snapshot. The user saw **garbled red/green lines veering downward**,
not black. The snapshot differs from the clean hybrid control only in the
live VP0 status sample; it does not include ESmart0 stride or scaler.
The programmed final pitch is 640 words (2560 bytes), matching native U-Boot
for this logo, but `rk` briefly enables ESmart0 with the unscaled defaults
before writing the scaled geometry and pitch. Native U-Boot sets up the
window and enables it last. The output suggests a plane setup issue more
strongly than a link-clock difference; the exact cause is unverified.

The enable-last follow-up passed QEMU's ordered-write and USB readback
checks, then produced the same garbled red/green lines on the stick. The
physical USB snapshot reports pitch `0x280` (640 words), source
`0x0167027f`, destination `0x0437077f`, scaler control `0x59`, and scaler
factors `0x552c553e`. Programming the final geometry before the only enable
did not fix the artifact. These are register readbacks, not measurements of
the scaler's active state or the AXI fetch pattern.

The rebuilt native U-Boot ESmart0 control with the same expanded snapshot
passed QEMU and returned its complete snapshot on the stick. Compared with
the garbled enable-last run, only `ESMART0_CTRL0` (native `0x0`, `rk` `0x4`)
and the live VP0 status sample differ. Pitch, scaler, sampled AXI and port
selection, and HDMI timing match. Bit 2 is in the CSC-mode field, not the
RGB-to-YUV enable bit; this difference alone does not establish causality.
Daniel confirmed that the rebuilt control displayed clean green/red. This
makes matching `ESMART0_CTRL0` in the otherwise unchanged enable-last `rk`
variant a controlled follow-up.

That variant passed QEMU and returned a complete hardware snapshot with
`ESMART0_CTRL0=0`. The picture was still garbled: red chunks on the left,
black alongside them, and descending red/green lines over most of the screen.
The expanded snapshots now match except for a live VP0 status sample. This
rules out the observed CTRL0 difference as a sufficient fix. The native
window routine still differs in its write sequence, uses U-Boot's register
backup, and programs window delay and scaler-related registers outside the
snapshot. Compare those ordered writes before choosing another hardware fix.

The ordered QEMU VOP2 traces of those exact two bundles differ only inside
the ESmart0 setup block. Both finish with the same window enable, and the
subsequent mixer, VP0 commit and standby-exit writes match in order and
value. Native U-Boot writes VP routing (`+0x18f4`), window delay (`+0x18f8`),
scaler de-ringing parameters/control (`+0x1044`/`+0x1040`), and AXI port
selection (`+0x1808`); the `rk` hook skips those writes. The native path also
programs the scaler before the framebuffer geometry and stages it through
masked writes; `rk` clears the scaler, writes temporary destination geometry,
then writes final geometry and scale. The trace narrows the comparison but
does not show which difference causes physical corruption. The next grouped
test is to retain native window setup (routing, delay, scaler and AXI) and
replace only the framebuffer address, pitch and geometry writes with `rk`.

The geometry-only bundle passed QEMU's ordered-write check and returned a
complete physical USB snapshot. Daniel reported that the picture looked
good. This validates the `rk` framebuffer address, pitch and geometry
writes with native U-Boot window setup. It narrows the plane corruption to
the remaining setup differences, without proving a specific register is
responsible or that standalone `rk` HDMI is fixed.

The grouped `rk` port of native ESmart0 setup subsequently passed QEMU's
ordered-write comparison against the native control (except the separately
validated geometry write ordering), returned a complete hardware USB
snapshot, and Daniel reported a good picture. This port is currently
diagnostic-only: the U-Boot hybrid provides the VOP register shadow, global
VOP initialization, mixer, clocks and VP0 commit. The standalone path has
not yet adopted or tested it.

The full-`rk` hybrid-sequence follow-up adapts the native ESmart0 port for
unscaled 1920x1080 and initializes its own shadow from the relevant MMIO
registers. The first QEMU attempt stopped after the framebuffer writes;
disassembly showed a compiler-combined unaligned 64-bit shadow store.
Changing the shadow to volatile 32-bit accesses eliminated the QEMU hang.
The corrected candidate passed the full QEMU gate (unscaled plane writes,
red/green screenshot, USB and emulated recovery), and its hardware run
returned a complete USB snapshot with 1920x1080 source and destination.
Daniel reported a black screen. This remains a diagnostic build, with U-Boot
display disabled before the separate EL3 `rk` payload: the successful hybrid
plane port was not sufficient to make the complete `rk` path visible.
Compared with the visible hybrid snapshot, VP0 DSP_CTRL, several clock/status
readbacks, the framebuffer address and the unscaled source geometry differ;
those differences do not establish a cause. Earlier stock U-Boot separately
proved unscaled 1080p output can work. Do not infer a fix from a single bit.

Follow-up: QEMU traces of the visible hybrid and black full-`rk` candidate
showed that the latter omitted a substantial group of BSP global/VP0 writes.
The fixed-1080p `RK3539_HDMI_NATIVE_GLOBAL_DIAG` variant replays the QEMU
control's captured global configuration as a diagnostic, not a general
register implementation. Its full-`rk` bundle passed the existing QEMU
gate and delivered a complete physical USB snapshot. Physical VP0 CRC for
green/black/green was `2bb1cdcb / 5eac77d4 / 2bb1cdcb`; HDMI input monitor
was `002c0058 / 01180094`. These observations indicate a repeatable
pattern-dependent VP0 CRC and expected input timing, not a verified TMDS
signal at the sink. Daniel confirmed that the display showed good color
bars. This establishes visible output for this exact grouped diagnostic full
`rk` EL3 display payload, not yet a general-purpose driver or proof of which
global write caused the earlier black screen. The path still enters the
separately linked `rk` payload after display-disabled U-Boot and uses the
fixed-1080p captured global sequence; it is not a standalone cold-boot test.

Normal-board integration constraint: `rk3539-tv-stick.elf` places its
post-DDR entry, resident OTG code and other `.early` text in the 0x2000-byte
DDR workspace gap at `0xfafdfb90`; the existing image measured 7536 bytes
there, leaving 656 bytes. The working EL3 HDMI diagnostic payload is 8144
bytes by itself (and also has a separate DRAM shadow). It cannot simply be
linked into that SRAM gap. The normal `tv-stick.c` proceeds into the OTG
loop, and the demonstrated arbitrary-address transfer/execution extensions in
`otg.c` are gated to the separate diagnostic rig; do not describe the rig
as the normal boot path. A standalone test needs a safe post-DDR DRAM
component placement/loading contract while retaining normal USB, direct
print, temperature handling, and host-requested MaskROM recovery. No such
integration or standalone hardware result is established by this experiment.

On Daniel's suggestion, the next test uses the existing `rk` post-DDR USB
rig to load the exact 8144-byte HDMI diagnostic into DRAM at `0x11000000`
and jump directly to it at EL3. No U-Boot or separate security-stage payload
is loaded or executed; the `rk` HDMI payload itself still performs the
captured 41-write security setup. QEMU passed the exact direct path, scanout,
USB/emulated recovery and checked storage-MMIO gates. On hardware DDR returned,
the payload was fully read back, and USB delivered a complete snapshot with
green/black/green CRC `2bb1cdcb / 5eac77d4 / 2bb1cdcb` and HDMI input timing
`002c0058 / 01180094`. Daniel confirmed visible color bars. Thus the tested
path needs no U-Boot initialization for HDMI, although it still uses the
stock DDR blob, the `rk` USB diagnostic rig, and the payload's captured
security setup. This is a USB-loaded DRAM diagnostic, not the normal board's
autonomous cold boot or a generalized VOP driver.

## rk with working hybrid PHY routines and VP0/PLL order: physical black

`--full-rk-hybrid-sequence` uses the original rk PHY routines (the ones
adapted into the visible U-Boot hybrid), selects the PHY clock before the
first pre-PLL pass, omits the extra VP0 pixel-reset pulse, commits VP0 post
configuration before leaving standby, and repeats pre-PLL programming
before QP/TMDS startup. The existing full-rk diagnostic QP and security
setup were unchanged. QEMU verified the exact bundle's write order and
passed its display, USB, checked storage-MMIO and emulated recovery gates.
The stick returned a complete USB snapshot, but the user reported black.
Sink input lock was not reported. The PHY routines and this ordering are
not sufficient outside the working hybrid's U-Boot display environment.

## rk default VOP mixer and framebuffer clean: physical black

The rk driver now configures the source-derived opaque single-plane VOP mixer
and cleans the initial framebuffer to PoC before display setup. The full-rk
U-Boot handoff variant, with the previously tested diagnostic HDCP accesses,
passed QEMU mixer, framebuffer, USB, checked storage-MMIO and emulated reset
gates. On hardware it entered and delivered the USB snapshot; the user
reported black. These grouped changes did not fix this display. Physical
storage isolation and physical recovery reset were not independently checked.

## Stock U-Boot with native-resolution framebuffer: physical green/red

The RAM-only stock source-U-Boot diagnostic used a 1920x1080 green/red logo
instead of the earlier 640x360 logo. QEMU verified VOP source and destination
both 1920x1080, colors, USB, checked storage MMIO and emulated recovery. The
physical run reused the prior QEMU pass after verifying bundle hashes, entered
the payload and returned the USB snapshot; the user reported green/red. Thus
native source resolution alone does not explain rk's black screen. This does
not rule out framebuffer contents, address, cache handling or VOP setup.
Physical storage isolation and recovery reset were not independently verified.

## U-Boot handoff to full rk display: physical black

In this diagnostic U-Boot display probe and logo setup are disabled. After
U-Boot runs, its EL3 MMU is disabled and it hands off to a separately linked
rk display diagnostic: rk clocks/reset, pins, HPD/EDID, Inno PHY, QP with
both HDCP accesses, and VOP2. This is a handoff, not rk code linked into
U-Boot or execution under U-Boot's MMU. The prebuilt bundle passed QEMU
clock/QP/VOP writes, framebuffer, USB, checked storage-MMIO and emulated
recovery gates. The physical payload returned the USB snapshot; the user
reported black. Physical storage isolation and recovery reset are unverified.

## U-Boot-hosted rk QP and PHY: physical green/red

The combined source-U-Boot diagnostic uses the rk PHY pre-PLL and power-on
sequences and the adapted rk QP path with both HDCP-related accesses, early
U-Boot AVI and vendor/CVTEM packet initialization, FLT reset and 50 ms delay.
U-Boot retains VOP2, clocks/resets and native HPD/EDID. The exact prebuilt
bundle passed QEMU checks for both transplants, HDCP writes, color, USB,
checked storage MMIO and emulated recovery. On hardware the rig entered the
payload and received its USB snapshot; the user reported green/red. This is a
working hybrid baseline, not standalone rk HDMI success or a complete rk
driver transplant. Physical storage isolation and recovery reset were not
independently verified.

## rk QP with both HDCP-related accesses: physical black

The explicit `--el3-hdmi-qp-hdcp` diagnostic adds U-Boot-style read-modify-
writes to TX +0x8e0 and +0x864 to the rk source-derived QP path, following
the captured security replay. QEMU verified both writes, framebuffer output,
USB return, checked storage MMIO and emulated recovery. On hardware the
payload completed and returned its RK snapshot via the gadget, but the user
reported black. The accesses did not halt this run; the replay cannot be
credited as the cause without a control. The pair is insufficient by itself
to make rk display. Physical storage isolation and recovery reset remain
unverified.

## rk QP packet initialization: physical black

The actual rk source-derived QP driver was extended with U-Boot's vendor
InfoFrame slot clearing and CVTEM disable, still excluding the two faulting
TX registers. The rig's QEMU HDMI, USB, checked storage-MMIO and emulated
recovery tests passed. On hardware the payload returned to the USB gadget
and delivered its RK snapshot; the user reported black. Physical storage
isolation and recovery reset were not independently verified.

## Stock U-Boot without HDCP-related QP accesses: physical black

Starting from the physically working source U-Boot baseline, omitting only the
read-modify-writes of TX +0x8e0 and +0x864 produced black on the physical
sink. The rig's exact payload passed QEMU, including an access-absence check,
and delivered its physical USB snapshot. This establishes that omission of
the pair is sufficient to lose the picture in that environment, not which
register matters or why. They previously caused EL3 faults in an older rk
demo: do not blindly add them to rk. The original LED diagnosis predates the
captured security replay; it did not record ESR/FAR or establish the cause.
Physical storage isolation and recovery reset remain unverified.

## U-Boot FLT reset in rk QP: physical black

Adding U-Boot's zero write to TX FLT_CONFIG0 (+0x160) before TMDS setup
to the early-AVI, delayed-AVMUTE and U-Boot packet-initialization variant
passed the rig's exact QEMU sequence, color, USB, checked storage-MMIO and
emulated recovery gates. The physical payload entered and delivered its USB
snapshot; the user reported black. Physical storage isolation and recovery
reset were not independently verified.

## U-Boot packet initialization in rk QP: physical black

The early-AVI and 50 ms delay variant was extended with U-Boot's vendor
InfoFrame and CVTEM packet initialization, keeping the original PHY and
excluding TX +0x864/+0x8e0. The rig's rebuilt payload passed QEMU packet,
color, USB, checked storage-MMIO and emulated recovery gates. It entered on
hardware and returned a USB snapshot; the user reported black. This group
alone did not restore the picture. Physical storage isolation and physical
recovery reset were not independently verified.

## U-Boot rk QP with early AVI: physical black

The early-AVI variant used U-Boot AVI setup before PHY power-on while retaining
the 50 ms delay. The user requested skipping QEMU for this exact payload;
the physical rig entered it, returned a USB snapshot, and the user reported
black. The exact payload's ordering and storage isolation were not checked in
QEMU, and physical recovery reset was not independently verified.

## U-Boot rk QP with AVMUTE delay: physical black

The `--rockchip-rk-qp-avmute-delay` RAM variant changes the black `rk` QP-only
control solely by adding U-Boot's 50 ms delay between PHY initialization and
clearing AVMUTE. The rig's exact rebuild passed QEMU QP-sequence, color, USB,
checked storage MMIO and emulated reset gates, entered the physical payload,
and received the snapshot. The user reported black. The delay alone therefore
did not restore the picture in this run. Physical storage isolation and
physical recovery reset were not independently verified.

## U-Boot with rk QP only

The `--rockchip-rk-qp` source-U-Boot variant retains U-Boot's clock/reset,
PHY, VOP2 and HPD/EDID while substituting rk's RGB/TMDS link and packet
sequence. It omits the previously faulting TX +0x864/+0x8e0 accesses. QEMU
verified the substituted sequence, green/red, USB snapshot, checked storage
MMIO and emulated reset. The user reported black on physical hardware; the rig
received the snapshot. All sampled values matched the green/red source-U-Boot
baseline except changing VP0 scanline/status 0xfdbe0cf0. This isolates the
black result to the QP substitution or its interaction with retained U-Boot
components, not one specific register; physical storage isolation and reset
recovery remain unverified.

## U-Boot with rk QP and display clock/reset sequence

The source U-Boot `--rockchip-rk-qp-clock` RAM diagnostic substitutes rk's
RGB/TMDS QP link/packet setup and injects rk's display clock gates, pixel-clock
selection and reset pulses, retaining U-Boot's PHY, VOP2 and HPD/EDID. U-Boot's
clock framework still runs; this is not a wholesale clock-driver replacement.
It omits TX +0x864/+0x8e0, which previously faulted in rk. QEMU verified the
write sequences, selected final clock fields, red/green output, retained USB,
checked storage-MMIO and emulated reset. The user reported black on the
physical display; the rig received the USB snapshot. Compared with the
working source-U-Boot snapshot, all 37 sampled registers matched except the
changing VP0 scanline/status register 0xfdbe0cf0. The snapshot does not cover
all registers, timing, framebuffer contents or electrical signaling. The
combined test does not isolate QP from clock/reset. Physical storage isolation
and physical recovery reset were not independently verified.

## Source U-Boot without `soc_id_init()`

The pinned source-built U-Boot was built with `rk3538.c` `soc_id_init()`
returning immediately, skipping its OTP-based board SoC identification. The
user reported green/red on the physical display and the rig received the
snapshot. The 948856-byte image SHA256 was
`dc2d13fb2ced687b3e8b44b7916c6cd0781ca31ba4426f81a37e263590da372c`.
Its exact variant passed QEMU display, USB, checked storage-MMIO and emulated
recovery gates. This does not disable all OTP access or establish what value
the unmodified function would have read on this stick. Physical storage
isolation and physical recovery reset were not independently verified.

## Offline VOP2 mixer transplant

`rk3539-hdmi-el3-vop-mixer` adds the RK3538 single-opaque-ESmart
overlay/mixer alpha setup using source-derived alpha calculations, on top of
the scaled framebuffer and QP/PHY diagnostics. Host tests cover alpha values
and VOP shadow/hiword access; QEMU verified the programmed mixer registers,
framebuffer colors, retained gadget, checked storage MMIO and emulated reset.
In these QEMU captures U-Boot's selected VOP wrappers wrote 79 distinct
registers; the prior `rk` scale variant wrote 29 and this variant wrote 58.
The capture mechanisms differ and U-Boot can have additional direct writes;
matching counts or values does not prove equivalent ordering, behavior or
physical output. On the stick the user reported a black screen; the rig
confirmed return to the USB gadget and received the snapshot. Physical
recovery reset and physical storage isolation were not independently verified.
It is not a full VOP2 transplant, and QEMU register readback is not proof of
physical mixer behavior.

## Source-derived ESmart scaling: physical black

The `rk3539-hdmi-el3-vop-scale` RAM diagnostic uses a 640x360 color-bar
framebuffer and source-derived RK3538 ESmart 3x scale-up factors and filters,
paired with the prior QP/PHY diagnostic paths. It retains the existing `rk`
VOP setup; this is not a full VOP2 driver transplant. QEMU verified scaling
registers and output colors, retained USB, checked storage-controller MMIO,
and emulated recovery. On physical hardware the user reported black; the rig
reported return to the gadget and delivered a complete snapshot. Physical
recovery reset and physical storage isolation were not independently verified.

## VOP2 source investigation (port not yet tested)

In Rockchip U-Boot v5 `drivers/video/drm/rockchip_vop2.c`, VP0 DSP_CTRL bit
21 is named `GAMMA_AHB_EN`; its LUT-loading routine sets it while writing
gamma RAM and then clears it. The source-built U-Boot physical snapshot read
`0x0026000f`, while the QP/PHY `rk` snapshot read `0x0006000f`. The name
does not explain why the bit remains set in that snapshot or establish its
effect on the stick. Do not copy the bit by itself. The same snapshots have
different ESmart source dimensions: U-Boot scales 640x360 to 1920x1080,
whereas the `rk` diagnostic scans a 1920x1080 framebuffer. A VOP2 port must
account for those distinct plane/scale paths and source sequencing rather
than treating the snapshots as equivalent. No new VOP payload has yet been
QEMU-gated or tested on hardware.

## Source-derived QP transmitter and PHY: physical black

The `rk3539-hdmi-el3-qp-port` diagnostic pairs the standalone Inno PHY
adaptation with a source-derived Rockchip U-Boot QP RGB/TMDS setup subset.
It retains `rk` HPD/EDID and VOP, and deliberately omits the previously
faulting TX accesses at +0x864 and +0x8e0; it is not a full U-Boot driver
transplant. The exact variant passed the QEMU color, gadget, checked storage
MMIO and emulated recovery gates. The user reported a physical black screen;
the rig confirmed return to the gadget and collected a complete snapshot.
Physical recovery reset and physical storage isolation were not verified.

## Standalone Inno PHY port: physical black

The `rk3539-hdmi-el3-inno-port` diagnostic replaces the prior `rk` PHY
sequence with a standalone adaptation of the Rockchip v5 RK3528 operations
used on RK3538, restricted to the 74.25/148.5 MHz RGB modes. It keeps the
comparison payload's VOP, transmitter, native EDID path and stock security
replay. The exact rig variant passed the QEMU color, gadget, checked storage
MMIO and emulated recovery gates. On the physical stick the user reported a
black screen; the rig reported the diagnostic returned to the gadget and
received the register snapshot. Physical recovery reset was not independently
verified. This does not rule out PHY/TX sequencing or electrical issues; the
port is not the complete generic U-Boot PHY driver.

## Rockchip source-built U-Boot: physical green/red

Rockchip `u-boot` v5 commit `18e35f2e75dd2c97c704c8a52ee9bffeef239165`,
`rk3538_defconfig`, was built from a clean git archive by
`scripts/build-rk3539-rockchip-uboot.py`. The user reported green/red on the
physical sink, and the Pi rig log confirmed direct-EL3 handoff and a complete
USB display snapshot. This is a source-built working display reference, not a
working `rk` HDMI driver. The tested U-Boot image was 949208 bytes, SHA256
`0e6f08e8ed236046b1c8074ae195adee6eaf1ab94de9ce4635c1c09f6d45a9ef`.

The RAM-only diagnostic retains the stick-derived control DTB, native HPD and
EDID, stock DDR and the same 41-write security shim as the earlier visible
vendor binary experiment. SCMI/OP-TEE and storage/USB boot paths are disabled;
source changes replace resource reads with the bounded RAM logo, prevent boot
device lookup and the unneeded U-Boot USB gadget registration, and override
the board boot command to enter the SRAM-gadget snapshot/recovery payload.
It does not load BL31 or BL32. The exact build passed the QEMU 1080p red/green
pixel gate, USB snapshot, checked storage-controller MMIO and emulated reset.
Physical storage isolation and the source build's physical EP0 reset have not
been independently verified. The driver code and diagnostic control DTB are
not proven identical to the stock binary's source/configuration.

## Direct EL3 vendor display: physical green/red with security replay

### Bare-metal rk VOP-first follow-up

Matched readback follow-up: both direct-EL3 payloads replayed the 41 writes;
the user reported black for rk and green/red for vendor U-Boot. Both returned
37 values over USB. Differences (rk / vendor) were `fd17006c=70/71`,
`fdbe0c00=0006000f/0026000f`, `fdb000b0=295/255`,
`fdb00884=0/002c0058`, `fdb00888=0/01180094`,
`fdbe1814=10000000/7df00000`, `fdbe1820=0437077f/0167027f`,
`fdbe0cf0=00040000/03368039`, `fd180408=e9/f9`. The framebuffer base and
source dimensions differ by design; scanline and HPD status are live values,
and monitor registers are not proof of transmission. All other sampled values
matched. No individual difference is established as the cause. Both QEMU gates
passed display, checked storage MMIO and emulated host recovery. Physical
vendor recovery and storage isolation were not independently verified.

Register definitions follow-up: Rockchip's `develop-6.1`
`drivers/gpu/drm/rockchip/dw_hdmi_qp-rockchip.c` uses
`RK3576_I2S_SEL_MASK` (bit 0) in `rk3538_io_path_init()` on
`RK3538_VO_GRF_HDMI_SWITCH` (+0x6c); it also identifies bit 2 as the HDCP2
GPIO input. Thus the observed bit-0 difference is an I2S path selection, not
an identified video control. The upstream DW HDMI QP header identifies
`+0xb0` as CMU status and bits 7 and 9 as audio/eARC clock-off indicators;
`0x295` versus `0x255` differs in bits 7 and 6, while both values masked by
`0x3f` equal the driver's `DISPLAY_CLK_LOCKED` value `0x15`. Bit 6 is not
identified by that header; neither the audio status nor I2S selection is
established as the cause of black video. The isolated I2S-select experiment
keeps HDCP and the unidentified VP0 bit unchanged.

Monitor timing follow-up: the QEMU-gated rk comparison variant waited up to
100 ms after HDMI setup before reading the same registers, without changing
HDMI configuration. On the physical stick the user reported black, but
`TX+0x884=002c0058` and `TX+0x888=01180094`, matching the earlier visible
vendor run; the earlier immediate rk snapshot had read zero for both. The
payload returned to the USB gadget. Thus the original difference was at least
consistent with sampling time, not evidence on its own of missing input.
The available driver names these monitor registers but does not define the
fields; matching values do not prove correct pixel data or physical TMDS.

The `--el3-hdmi-vop-first` RAM-only diagnostic retained the 41 security
writes, stock framebuffer, late AVI and existing PHY setup, but configured
VP0 and its framebuffer before TX link and packet setup. A QEMU trace of the
exact direct-EL3 vendor security-replay bundle confirmed VOP route writes
before TX+0x968. The rk variant's QEMU gate confirmed the same ordering,
rendered its color bars, saw no accesses in the checked storage-controller
windows and passed host-requested recovery reset. QEMU does not model the
physical HDMI link or firewall.

On the stick, DDR returned success, the payload readback was verified, and
the HDMI diagnostic returned to the USB gadget with result code 0, packet
enable `0x2008` and VP0 control `0x6000f`. The user reported a black screen.
The operator failed to reconfirm display readiness immediately before the
run; the user had said it was on earlier. Physical recovery and physical
storage isolation were not independently verified. This result does not
establish that a VOP-first ordering is sufficient for physical HDMI output.

**Result:** the user reported a visible green-and-red image on the physical
display with vendor U-Boot entered directly at EL3, without loading BL31 or
BL32. The immediately preceding direct-EL3 vendor runs without this security
replay were black, including a buffered-console run the user confirmed started
with the display on. This is a strong differential lead for the security setup,
not proof of which register, field, or combination enabled the picture. The
sequences also ran at different times; repeat and isolate before calling it a
confirmed individual-register fix. It does not establish that the `rk` HDMI
driver works or explain its earlier BL33 reset.

The Pi rig's `--vendor-direct-security` variant ran the stock DDR blob from
SRAM, verified RAM uploads, then entered a 384-byte EL3 shim at `0x700000`.
The shim replays the **41** entries, in the same order, from
`stock_security_setup()` in `futo-bootloader/rk/src/rk3539/hdmi-el2.c` and
jumps to the modified vendor U-Boot at `0x200000`. This is the entire captured
sequence, including SGRF/PMUSGRF and other security/GRF registers—not an isolated
SGRF bit. Some register semantics remain unidentified; QEMU does not emulate
the firewall, and this replay must not be described as a general security API.
The U-Boot control DTB disables SCMI and OP-TEE, and the bounded RAM logo reader
supplies a 640x360 BMP; normal HPD and native physical EDID are used. The
on-screen picture observation is the user's, not a QEMU inference.

Physical handoff evidence: stock DDR returned success; verified RAM transfers
were U-Boot 1,601,028 bytes at `0x200000`, logo 691,254 at `0x10000000`,
snapshot/recovery 892 at `0x11000000`, zeroed console buffer 4,100 at
`0x12000000`, and security shim 384 at `0x700000`. No BL31 or BL32 was staged
in this run. The SRAM upload tool returned `LIBUSB_ERROR_IO` on its final
transfer, but the rig checked its entry and distinguishing SRAM bytes before
proceeding. Complete `VENDOR-SNAPSHOT-BEGIN/END` and `UBOOT-CONSOLE-BEGIN/END`
records arrived over USB. The 32 reported VOP/TX/PHY/clock values matched the
previous black direct-EL3 run, including framebuffer `0x7df00000`, VOP route
`0x80100033`, TX packet enable `0x2008`, PHY `b0=0x0e`, `b2=0x0f`, `be=0x70`.
Those samples do not cover framebuffer contents, all registers, or actual TMDS.
The physical buffered console again ended at `boot mode: None`; later display
messages were not captured. Hook coverage, cache visibility at the MMU-off
handoff, and USB queue loss have not been separated. QEMU had captured the
later output. No UART commands or Linux boot were used.

QEMU gate for this exact build: color image 1920x1080 with 1,036,800 red and
1,036,800 green pixels; buffered U-Boot display log and register snapshot over
USB; host-requested recovery reset; no accesses in the checked SD/eMMC/SPI/NAND
controller windows. This digital test does not prove physical TMDS, security
behavior, or physical storage isolation. U-Boot still attempts boot-device and
vendor-storage operations in software even though the storage DT nodes are
disabled. Physical recovery for the immediately preceding buffered-console
variant was explicitly verified via EP0 and re-enumeration as `2207:351b`;
the security-replay run's gadget remained enumerated as `2207:353a` after the
host logger timed out. On user request, its EP0 recovery reset subsequently
completed and the stick re-enumerated as MaskROM `2207:351b`. Earlier
user-approved hardware testing accepted the storage-isolation limitation.

SHA256 for the tested build: U-Boot
`863c83c602cf39be1e0f856ac9284b4a8d11cc114ef1dc1b94d22c509c2d2abd`,
security shim `9ffa3a3edee8108d601f99741148837d45a32b921eae18d7e68fa91f8a8e97b5`,
snapshot `db7800b166f25fc0569bdc0074b8dc71fcf795e25f22d48829ab9866ca54ce61`,
logo `7d7eb744df8125bdc358eebfb1dba1d07218c651b175fe449ba8fe94c1f45ff0`.
The shim source is `scripts/rk3539-vendor-el3-security.S`; bundle construction
and gates are in `scripts/build-rk3539-vendor-display-bundle.py` and
`scripts/test-rk3539-usb-read.py`. The Pi rig normally rebuilds and gates before
upload; check the user's display is powered and ready before another run.

Next: isolate and understand the security writes with controlled comparisons,
preserving thermal protections, USB and recovery, before incorporating any
change in `rk`. Do not conflate a vendor U-Boot picture with a fixed `rk` driver.

## Vendor U-Boot direct EL3 QEMU experiment

The SRAM/DDR rig jumped directly to the RAM vendor U-Boot display bundle at
0x200000 at EL3, without loading BL31 or BL32. The original control DTB failed
its SCMI-over-SMCCC base protocol probe before display setup. Disabling SCMI
alone exposed an SMC exception (ESR_EL3 0x5e000000, x0 0xbf00ff01); that ID
also occurs in vendor BL32. With both SCMI and OP-TEE nodes disabled in a
QEMU-only control DTB, U-Boot reached VOP setup and Inno HDMI PHY power-on,
selected the QEMU sink's 1080p60/VIC 16, and TX packet enable read 0x2008.
The QEMU HDMI screendump was a 640x480 mostly black placeholder, not a
demonstrated image. U-Boot still attempted boot-device/vendor-storage operations
in software, and the retained USB/recovery service normally provided by BL31
was not tested. This experimental variant is not safe for a hardware run.

Follow-up QEMU-only recovery experiment: a direct EL3 snapshot payload calling
the resident gadget functions first faulted with an instruction permission
abort because U-Boot's EL3 mappings do not permit execution of the SRAM gadget.
A diagnostic variant that clears SCTLR_EL3.M before the SRAM calls delivered
the snapshot over USB, showed no MMIO in the checked storage windows, and passed
the emulated host-requested recovery reset. The cache and MMU transition is not
validated on hardware; the vendor software still attempts storage operations.
These QEMU results do not establish physical storage isolation or safe
recovery, so the variant must not be used on the stick yet.

User authorized a subsequent direct-EL3 hardware attempt accepting the
unverified isolation. `--vendor-direct-el3` gated its rebuilt bundle in QEMU,
then staged only U-Boot, the logo and direct recovery payload from RAM; neither
BL31 nor BL32 was loaded. The user reported a black screen. The complete
physical snapshot arrived over USB, and every one of its 32 reported values
matched the earlier visible vendor BL31/BL32 snapshot below, including the
framebuffer address, timing, TX and sampled PHY registers. This does not check
framebuffer contents, unlisted registers, clocks electrically, or cache state.
The gadget remained enumerated after host logger timeout; physical EP0 reset
was not requested or verified. Storage isolation remains unverified on hardware.

QEMU display follow-up: the placeholder was caused by the RK3539 VOP model
rejecting scaled ESmart0 scanout (vendor uses 640x360 scaled to 1920x1080).
The digital model now performs nearest-neighbor scaling. The direct-EL3 QEMU
gate captures the HDMI surface and checks aligned RGB pixels: 1920x1080,
1,036,800 red and 1,036,800 green pixels; USB snapshot, checked storage MMIO
and emulated host recovery gates also passed. This is not electrical TMDS
emulation and does not explain the physical black screen.

The later direct-EL3 buffered-console run reached the USB snapshot with the
display on; the user reported black. Its 32 sampled display registers matched
the earlier visible vendor-chain snapshot. Buffered output arrived but stopped
before the display log, so complete console coverage is not established. On
user request, the host subsequently issued the gadget EP0 reset: the request
completed and the stick re-enumerated as MaskROM `2207:351b`.

## Vendor BL33 versus rk BL33 QEMU MMIO comparison

The RAM-only vendor display bundle and UART-instrumented rk driver bundle were
rerun under the same vendor BL31/BL32 chain. Both completed their QEMU display
and host-recovery gates; the checked storage-controller windows were quiet.
This is a digital model, not a physical picture or an access-permission test.
The captured writes show:

* Both write VO_CRU+0x300 `c0004000` and read/modify/write TX+0x968 to zero;
  vendor does the clock selection before VOP configuration and the TX update
  after it, whereas rk selects the clock and updates TX before configuring VOP.
  Vendor also accesses TX+0x968 multiple times. This does not prove the same
  register access is safe or unsafe on the physical stick at either point.
* Vendor configures VP0 and its framebuffer before TX link and packet setup;
  rk sets TX link first, then pulses VP0 pixel reset and configures VOP. Both
  traces write VOP+0x304 `80100033` and +0x670 `14000000` for this mode.
* Vendor's PHY sequence explicitly powers down lanes and clears b0 bit 2
  before post-PLL programming, then sets b0 bit 2 after lock; rk's current
  variant sets it during pre-PLL setup and does not repeat the later toggle.
  The PHY-only physical snapshot nevertheless matched the seven measured PHY
  values; that does not establish equivalent timing or electrical output.
* Vendor writes VO_GRF+0x6c `00710071`; rk writes `00740070`. These are
  hiword-masked writes, not directly comparable final values. Vendor enables
  AVI before PHY power-on; this rk bundle uses late AVI. Neither distinction
  is proven responsible for the reset.
* Both traces include the same early PMU writes at +0x14/+0x18/+0x1c. Their
  meanings and the actual physical VO power/idle state are not established by
  these writes or QEMU. Do not infer that the physical domain is powered from
  the trace alone.

The runs do not reproduce the hardware disconnection. In particular, the
partial USB checkpoint after TX_LINK is not proof the TX+0x968 operation
completed or caused the reset. Do not replay vendor TX+0x864 or +0x8e0:
previous physical accesses faulted. The physical UART capture described below
was supplied by the user; the QEMU UART is separate evidence.

**Earlier rk hardware result:** the purple strip disappeared after Clear AVMUTE, but the white-then-bars run showed black. The test loaders ran from RAM; physical storage isolation was not independently verified.

## Stock bootloader comparison in QEMU (32-bit Android image)

The packaged bootloader was traced against QEMU's selectable HDMI-class 1080p
sink, not the physical capture card. The 32-bit Android kernel reached second
stage init, but the transmitter/PHY initialization below is **bootloader**
traffic; no later complete Android transmitter modeset was identified. The
QEMU PHY model was corrected so post-PLL lock no longer requires the TMDS
driver enabled first. The bootloader then completed its PHY sequence and the
S13 Ultra boot logo appeared through QEMU's digital link-readiness gate. This
does not validate physical TMDS output, packet contents on the wire, HDMI
electrical levels, or behavior with the real display's EDID.

Provenance caveat: these QEMU runs used `rk3539-android-software.qcow2`, not
a verified byte-for-byte dump of the stick's installed eMMC. Its U-Boot region
at disk offset 0x800000 matches the first 1 MiB of the repackaged
`images/rk3539/s13-android-emmc.img`; the disks differ elsewhere, including
offset 0x8000. The repacked image derives from the S13 update package. The
running QEMU guest identifies itself as U-Boot v5 (Aug 11 2026) and executes
Rockchip DRM/VOP/HDMI initialization. This does not establish that the stick's
installed U-Boot is the same binary or that it initializes display on hardware.

Comparison with the late-AVI, native-EDID, solid-green `rk` diagnostic:

| Area | Captured bootloader vs `rk` | Interpretation |
| --- | --- | --- |
| PLL and lane values | 1080p pre-PLL `a1..a6 = 01,f0,63,15,41,42` and post-PLL `ab=01, ac=0a, ad=00, aa=0e`; `bf=24`, `c0=44`, `b5..b8=0f`, `bb..bd=00`, `b4=07`, `be=70`, `b2=0f`, `c7=76`, `c5=83`, `c8..cb=0a`, `d8:d9=01:40` match the programmed `rk` values. | These are writes, not proof of equivalent reset state or electrical signal. |
| PHY power sequence | Bootloader powers the PHY down, clears `b0` bit 2, programs post-PLL and lanes, waits for `af` lock, programs termination and counter, then sets `b0` bit 2, writes `b2=0f`, and toggles `02` from `80` to `81`. `rk` sets `b0` bit 2 during pre-PLL setup and does not explicitly set it again after post-PLL lock. | Best isolated sequencing hypothesis; pre-PLL lock on the physical stick has previously required the existing early setup to complete, so do not simply assume the early write is unnecessary. |
| PHY IRQs | Bootloader writes `05=22`, `07=22`, `cc=0f` after the toggle; `rk` writes `cc=0f` earlier and leaves `05/07` alone. | Difference, but not yet shown necessary for output; avoid enabling interrupts blindly. |
| AVI contents | Bootloader writes QP `+be0=000d0200`, `+be4=00281027`, `+be8=00000010`, `+bec/+bf0=0`; `rk` writes `000d0200`, `08200037`, `00000010`, `0`, `0` for 1080p. Both checksums sum to zero with HDMI header 82 02 0d. | Different AVI flags and quantization declaration; the bootloader used QEMU's EDID, so copying these bytes onto the physical sink would not be an EDID-matched comparison. |
| Packet order | Bootloader writes AVI and enables bit 13 before PHY startup, then sends Clear AVMUTE and enables bit 3; final `+aa8=2008`. Late-AVI `rk` writes AVI after PHY startup, sends Clear AVMUTE, then enables AVI, also ending at `2008`. | Late AVI contents and enable were already tried on physical hardware and remained black. Enable readback does not prove packet transmission. |
| Other QP writes | Bootloader writes `+8e0=1`, `+864=200`, `+160=0`, `+a9c=0`, and zeroes `+bc0..bdc`; `rk` does not mirror these. Both set HDMI mode, disable scrambling, and issue Clear AVMUTE `+aac=2`. | Do not replay blindly: `+864` was previously reported to fault on the stick; HDCP/interrupt and inherited-state differences need identification. |
| VO GRF | Bootloader writes `+68=00ff0000` and `+6c=00710071`; `rk` writes `+68=00ff0000` and `+6c=00740070`. | Hiword masks differ: bootloader changes bits 0,4,5,6; `rk` changes bits 2,4,5,6. Bits 1 and 3, previous state, and actual register semantics must be checked before an experiment. |
| VOP route/timing | Bootloader writes HDMI interface `+304=80100033`, total/sync `+c48=0898002c`, `+c50=04650005`, active windows `+c34=00c00840`, `+c38=00290461`, scale `+c3c=10001000`; `rk` programs the same for 1080p. | Solid background CRC verified color-dependent VP0 output on physical hardware, but downstream routing and electrical output remain unproved. |
| VOP composition | Bootloader uses ESmart0 framebuffer `+1810=00400001`, background 0, and mixer/VP control writes including `+c00=0006000f` and `+670=14000003`. `rk` uses VP0 green background, disables framebuffer DMA, and writes `+c00=0000000f` / `+670=14000000`. | Deliberately different isolation setup, not necessarily a fault. Later trace writes also include Linux/page flips; do not treat all distinct values as a single boot state. |
| Clocks/pins/reset | Both select PHY-derived VP0 clock and use the same basic DDC pin selections, but the bootloader has multiple clock, gate, reset, GRF and pinctrl writes across boot stages; `rk` uses its own minimal setup. | A complete effective clock/GRF state comparison remains open; raw hiword writes alone cannot establish final hardware state. |

Candidate next test: add an isolated late-TMDS-driver-enable variant, preserving
the known-good pre-PLL lock setup and all native EDID / VP0 / packet choices.
Confirm its exact ordering in an HDMI-class QEMU trace and gadget return, then
run only from RAM on the stick. Do not touch the previously faulting `+864`,
change SGRF, force a mode, or bundle AVI/GRF changes into that experiment.
Record PLL/driver status only at already safe checkpoints. If it does not help,
compare sink-appropriate AVI generation and the GRF mask in separate tests.

Late-driver test: the EL3 RAM-only variant retained the earlier pre-PLL setup,
cleared `b0` bit 2 before post-PLL setup and re-enabled it after lock. QEMU's
HDMI sink reached `+aa8=0x2008` and the gadget returned. Two hardware runs
also returned to the gadget with `+aa8=0x2008`, green VP0 background and
approximately 60 Hz scanout. The display was off at the start of the first;
on the repeat with the display on, the user reported black. This weakens the
isolated late-driver hypothesis, but is not a full bootloader PHY power cycle.

Stock-AVI contents written late: QEMU's HDMI branch verified `+be4=00281027`,
`+aa8=2008`, and gadget return. The RAM-only physical run returned with green
VP0 background and `+aa8=2008`; the user reported a black screen. That does
not establish which packets were transmitted, or rule out all AVI variants.
On a repeat with a post-start readback, the physical stick retained
`+be4=00281027` and `+aa8=2008`, returned to the gadget, and remained black.

Stock-AVI contents written before PHY startup and AVI re-enabled afterwards:
QEMU retained `+be4=00281027`, but on the physical stick the post-start read
returned `+be4=00000000` with `+aa8=00002008`; the gadget returned and the user
reported black. The contents were lost between the early write and readback;
the exact write/reset responsible is not established. This is an emulation
gap and explains why simply restoring the packet-enable bit is insufficient.

AVI scheduler test: with the late, retained stock AVI contents, explicitly
clearing `PKTSCHED_AVI_FIELDRATE` (`+a9c` bit 12) completed and returned to
the gadget; `+be4=00281027`, `+aa8=2008`, user reported black. QEMU verified
the masked write preserves bit 13. The physical test did not record the old
field-rate value, so it is not known whether this changed the hardware state.

Vendor-style PHY cycle: after the proven pre-PLL setup, the RAM-only variant
powered down lanes, serializer, post-PLL, RX-sense and bandgap, masked PHY
interrupts, then performed post-PLL setup and restored the bandgap, lanes,
`pdata_en` and RX-sense. It deliberately did not enable PHY IRQs. QEMU and
hardware returned to the gadget; hardware retained `+be4=00281027` and
`+aa8=2008`, VP0 measured about 60 Hz, and the user reported black.

VP0 dither test: RK3538 vendor register definitions identify `+c00` bit 17 as
`dither_down_en` and bits 19:18 as `dither_down_sel`. Setting bits 17 and 18
to reproduce the captured bootloader value gave hardware readback
`+c00=0006000f`; AVI contents remained `00281027`, packet enable `2008`,
VP0 measured about 60 Hz, and the gadget returned. User reported black.

Stock framebuffer/security experiment: moved the color-bar framebuffer from
`0x08000000` to `0x10000000`, outside the `0x08400000..0x089fffff` BL32
region recorded in the QEMU stock-chain trace. Replayed the captured DDR
firewall and boot SGRF/GRF writes in `hdmi-el2.c` and used stock-like ESmart0
and dither controls. QEMU showed eight bars and returned; the physical stick
also returned with the expected display-control and AVI readbacks, but the
user reported black. The security writes were not read back and QEMU does not
model the firewall; the result does not establish that VOP DMA could access
the buffer or that all physical protection settings took effect.

Framebuffer CRC follow-up with the same security writes, framebuffer at
`0x10000000`, explicit D-cache clean and stable green/black/green frames:
physical VP0 CRCs `3dc5a830`, `5c501997`, `3dc5a830`, respectively. Gadget
returned, packet enable was `2008`, and scanout remained approximately 60 Hz.
The color-dependent CRC is strong evidence that framebuffer changes reached
the VOP post-processing CRC tap in this configuration, not proof of HDMI
transmission. There was no matched CRC control without security writes, so it
does not identify which settings enabled access or prove all took effect.

Post-start physical read-only snapshot with the stock-security framebuffer
variant: `VOP+304=80100033`, `VOP+c04=00000000`, `VOCRU+300=00004006`,
`VOCRU+304=00002001`, `VOCRU+800=00000000`, `VO_GRF+68=00000000`,
`VO_GRF+6c=00000070`. Gadget returned; display black. The RK3538 clock driver
defines VOCRU+300 bits 15:14 as VP0 parent: value 1 selects HDMI PHY pixel IO,
matching the intended configuration and the bootloader's captured masked
write `c0004000`. Relevant VOCRU+800 VOP/PHY/TX gates bits 3,4,5,11,12,13
are clear (enabled). QEMU GRF and CRU stubs expose raw writes rather than
merged hiword state, so their numeric readbacks are not hardware comparisons.
The remaining VO_GRF+6c bit-0 difference with the bootloader is the vendor
driver's I2S selection, not established as a video-routing difference.

Physical sink EDID captured over the RAM-only gadget: both 128-byte blocks
passed the firmware's checksum validation; the base advertises one extension.
Monitor name `DOPESPLAY`, serial text `demoset-1`. The preferred base DTD is
1920x1200 at approximately 60 Hz (160.27 MHz pixel clock); the CTA extension
also advertises VIC 16 (1080p60), VIC 31 (1080p50) and VIC 4 (720p60), and
an HDMI Licensing VSDB. This is the EDID presented to the stick, potentially
by the capture device, not necessarily the physical panel's own EDID.

```
00ffffffffffff0066abc1c10311023313220103801e13783efbf5965d5a91291e5054010800d1c0818081c0d1c001010101010101019b3e80c870b03c40302035002ebc1000001e000000fc00444f504553504c41590a202020000000ff0064656d6f7365742d310a203020000000fd0038411e5a12010a2020202020200157
020329f246101f22212004e200d5e305c00023097f078301000067030c001000383ce6060501626200333680a070381f403020350025a51000001e9b3e80c870b03c40302035002ebc1000001e000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000058
```

Same-EDID QEMU comparison: a disposable copy of the emulator was supplied the
two checksum-validated blocks above; the stock image ran on a snapshot. Stock
U-Boot selected 1920x1080p60, CTA VIC 16, 148.5 MHz, despite the preferred
1920x1200 DTD. It reached the HDMI startup and wrote `VOP+304=80100033`,
`+c48=0898002c`, `+c50=04650005`, `TX+be4=00281027`, and final
`TX+aa8=2008`. The `rk` stock-framebuffer variant with the same EDID returned
to the gadget and QEMU rendered the bars. Both QEMU traces wrote
`VOP+670=14000000` in this run: the previously recorded `14000003` is not a
universal bootloader setting and must not be assumed the relevant final state.
Stock still writes AVI before the PHY cycle and `rk` writes it afterward;
the early hardware write was previously observed to be lost, so this QEMU
comparison does not justify replaying it. The QEMU output is a digital model,
not verification of the physical link or packet delivery.

Vendor U-Boot from RAM follow-up: the existing `--rig --stock-regions
--stock-boot --stock-tee --stock-vendor` QEMU test loaded the packaged BL31,
BL32 and BL33 via OTG and reached the vendor U-Boot prompt without Linux.
Repeating it with the captured EDID and an empty emulated disk did **not**
initialize display: it scanned MMC, failed to load the kernel DTB, and tried
the Android and FIT storage boot paths before reaching the prompt. By contrast,
the packaged disk boot loaded `rk-kernel.dtb` and resource data before its DRM
initialization. No corresponding hardware launch was attempted: the vendor
handoff has not been verified to preserve the resident USB gadget and recovery,
and its default boot sequence violates the no-storage-fallback requirement.
Supplying the DTB/logo from RAM, avoiding early storage accesses, and retaining
recovery must be solved and QEMU-tested before a physical attempt.

QEMU-only proof of the vendor display path without disk resources: replacing
the control DTB with a full display-capable stick DTB, disabling its storage
and OTG nodes, replacing the default autoboot command with an echo, and
intercepting vendor resource reads to copy a preloaded 640x360 BMP from RAM
made the packaged U-Boot reach `VOP VP0 enable Esmart0[640x360->1920x1080]`,
`dw_hdmi_setup HDMI mode`, and `Inno HDMI PHY Power On`, then its prompt.
It still attempted to find a boot device for DTB/baseparameter/vendor storage;
disabled DT nodes resulted in `No plat g_bootdev found` in this model. The
resource interception returns the same BMP to every request and is strictly an
exploratory emulator hack, not a safe hardware payload. A 16x16 image caused
an out-of-range scaling error. No screenshot or physical TMDS was verified.
The vendor BL31/gadget and host recovery still require separate proof.

The QEMU-only resource handler was narrowed to `logo.bmp` and
`logo_kernel.bmp`, with bounded offsets and copy lengths; all other requests
return `-ENOENT`. The 640x360 test again reached vendor VOP and HDMI PHY
startup and the harmless U-Boot prompt. A separate vendor BL31 SMC-to-gadget
probe failed with an EL3 instruction abort at `0xfafea070`: the resident SRAM
is non-executable under its default mappings. Do not run this handoff on the
stick until executable mappings, gadget service and host recovery have all
been verified together with display initialization.
An exploratory QEMU-only mapping hook using the vendor BL31's matching
`mmap_add_region` and platform mapping routines added executable SRAM and
service-page mappings. The focused SMC probe then executed the resident log
enqueue and preserved PSCI version calls. That probe did not verify USB gadget
polling or EP0 recovery; those remain separate gates.

Follow-up: `scripts/build-rk3539-vendor-display-bundle.py` produces the
version-pinned diagnostic bundle, and `scripts/test-rk3539-usb-read.py
--rig --address-protocol --address-boot --address-tee --vendor-display-bundle`
tests the same generic USB jump used by the Pi runner. QEMU verified vendor
VOP/HDMI initialization, an EP0 host-requested recovery reset, and no MMIO
reads or writes in the checked SD/eMMC/SPI/NAND controller windows. The
emulated screenshot remained blank; this is not a visible-output pass.
`run-rk3539-pi-rig.py --vendor-display` builds and gates the bundle before a
RAM-only hardware attempt; hardware behavior and recovery remain unverified.
U-Boot still attempts boot-device and vendor-storage operations in software;
the disabled DT nodes made those fail in QEMU, not a proof of physical isolation.

Physical RAM-only vendor-display run: all eight firmware, logo and parameter
regions were read back successfully before EL3 handoff. The user reported a
visible green-and-red image. The USB gadget remained enumerated as `2207:353a`
after the host logger's 60-second timeout, but enumeration alone does not prove
that EP0 recovery is responsive. Linux was not launched. This confirms visible
output with this modified vendor chain and native sink EDID; it does not prove
which initialization difference fixes `rk` or independently verify the absence
of physical storage accesses.

Working vendor physical snapshot, read after vendor HDMI init via the RAM
snapshot payload: VOP `+304=80100033`, `+670=14000000`, `+c00=0026000f`,
`+c04=00000000`, `+c34=00c00840`, `+c38=00290461`, `+c48=0898002c`,
`+c50=04650005`, `+1810=00400001`, `+1814=7df00000`,
`+1820=0167027f`, `+1824=0437077f`; VOCRU `+300=4006`, `+304=2001`,
`+800=0`; VO_GRF `+68=0`, `+6c=71`; TX `+44=0`, `+b0=255`,
`+884=002c0058`, `+888=01180094`, `+960=0`, `+968=0`, `+aa8=2008`,
`+be4=00281027`; PHY indexed registers `a0=0`, `aa=e`, `ab=1`, `ac=a`,
`b0=e`, `b2=f`, `be=70`, `02=81`. Snapshot arrived over USB; gadget remained
enumerated. The vendor framebuffer is 640x360 scaled to 1920x1080, unlike
the prior 1920x1080 `rk` bars. Vendor VP0 `+c00` differs from earlier `rk`
readback by bit 21; the RK3538 driver does not identify that field. PHY `b0`
also needs a matched physical `rk` read before calling it a difference.

Matched physical `rk` PHY snapshot: `b0=e`, `a0=0`, `aa=e`, `ab=1`,
`ac=a`, `b2=f`, `be=70`, all equal to the working vendor snapshot. The
RAM-only diagnostic returned to the gadget loop; Linux was not launched.
This comparison covers register values after initialization, not timing,
write sequence, or unsampled PHY state. `rk` VP0 `+c00=0006000f` still
differs from vendor `0026000f` at bit 21, whose RK3538 meaning is unconfirmed.

Vendor BL31/BL32 -> rk HDMI driver as BL33: the combined QEMU test reached
driver success, emitted its USB result, accepted host recovery, and recorded
no accesses in the checked storage-controller windows. On the stick all RAM
regions verified before handoff, but USB failed about one second after the
jump and the device re-enumerated as MaskROM `2207:351b`; no BL33 result was
received. The cause and how far the physical chain progressed are unknown;
QEMU success does not establish physical driver entry or recovery.
An instrumented retry emitted `RK`, the first two bytes of `RK-BL33-ENTER`,
then lost USB about 1.02 seconds after handoff and returned as MaskROM. This
confirms execution reached the BL33 entry and its USB print service, but not
that HDMI initialization began. Neither an EL2 fault marker nor a completed
driver result arrived; the reset cause is unknown. The instrumented variant
passed the combined QEMU initialization and recovery gate before the retry.
The subsequent USB-only BL33 control (same entry, USB service and recovery;
no HDMI/VOP accesses in the probe) passed QEMU and, on the stick, printed the
complete entry marker, a two-second wait marker, completion marker and result.
After the host timeout the gadget remained enumerated as `2207:353a`; physical
host-requested recovery was not tested. This control makes a universally broken
BL33 handoff or USB service less likely, but the earlier truncated output does
not establish precisely where the driver variant failed.
The subsequent checkpointed driver BL33 run completed on the stick and
remained enumerated as `2207:353a`. It reached framebuffer preparation,
clock/pin/reset setup and pins-ready, then returned result `1` (HPD timeout);
`PMU_GRF+0x408` read `0`. It did not reach EDID or PHY initialization. Thus
this run did not reproduce the prior reset and cannot yet compare active HDMI
output with U-Boot. USB checkpoints change execution timing. Physical host
recovery was not exercised on this run.
With the display powered on, the same checkpointed BL33 run passed HPD and
EDID, reached PHY start and TX setup, and emitted stage `07` (TX_LINK). USB
then stopped during the next partial checkpoint and the stick returned to
MaskROM after approximately 0.94 seconds. No fault report or final result
arrived; buffered output and instrumentation mean the partial line does not
identify the exact faulting operation or reset cause. No visible-picture
result was established by this log.

| Test | Result |
| --- | --- |
| QEMU 1080p60 framebuffer and payload handoff | All eight color bars rendered correctly. QEMU does not verify the physical PHY or HDMI signal. |
| MaskROM LED-only control and timed demo reset | Confirmed RAM loader execution and automatic return to MaskROM after roughly 10 seconds. |
| HPD, DDC pad settings, SDA timing and EDID retries | HPD worked with the display connected; DDC completed but EDID was invalid. Bypassed EDID for fixed-mode tests. |
| Fixed 1080p60 transmitter setup | LED codes located CPU faults at the HDCP2 and frame-composer rekey registers. Skipping both let the display show the purple strip. |
| VP0 active window, scaling, HDMI pixel packing, pixel-domain reset and latch enable | No visible change. |
| VP0 solid background, ESmart0 disabled and framebuffer untouched | Same strip at both 1080p60 and 720p60. The artifact does not require framebuffer DMA or the higher TMDS rate. |
| VP0 frame counter and HDMI clock monitor at 1080p60 | Four blue flashes: VP0 scanned near 60 Hz and the controller reported its input, video and link clocks on. This does not prove correct pixel delivery or TMDS electrical output. |
| BSP TMDS startup order: VOP2 configured, then QP video enabled, then PHY TMDS and `pdata_en` | Same purple strip, four blue flashes. Returned to MaskROM after 9.382 s (USB 056 → 057). |
| Explicitly disable VP0 post sharpening with all planes off, as the BSP does to avoid stripes | QEMU confirmed the write. On retry with the display awake, the same purple strip and four blue flashes remained. Returned to MaskROM after 9.650 s (USB 058 → 059). |

| Read QP input format and timing monitor at 1080p60 | Same purple strip, four blue flashes: RGB 8 bpc and candidate values for 1920×1080 active, 2200×1125 total. The BSP does not define the timing fields, so those matches are suggestive only. Reset after 9.644 s (USB 059 → 060). |
| Send Clear AVMUTE after TMDS startup, matching the BSP | Purple line gone; four blue flashes. Whether the screen turned green is unconfirmed. The RAM run reset after 9.677 s (USB 060 → 061). |
| 1080p60 white-then-bars with Clear AVMUTE | QEMU verified all framebuffer pixels. On hardware: black screen, steady blue (VP0 scanning and QP clocks on). Reset after 10.556 s (USB 061 → 062). |

See the [detailed bring-up log](plan.md#rk3539-rk-bootloader-hdmi-demo) for register-level changes and USB observations.
