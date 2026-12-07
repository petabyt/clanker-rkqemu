# S13 Android 32-bit diagnostic boot

This is an emulator-specific experiment, not an unmodified firmware boot.
The original firmware package and `images/rk3539/s13-android-emmc.img` are
not written during tests. The guest will format blank userdata, so all runs
use a disposable QEMU block snapshot.

The diagnostic image `build/rk3539/s13-android32-boot.img` is a sparse copy of
the repackaged Android disk. Its eMMC LBA 64 ID block comes from the existing
`build/rk3539/emmc-uboot.img` (vendor DDR and SPL); the `uboot` partition
contains the diagnostic TF-A/U-Boot FIT. All Android partitions, including
`boot`, remain from the firmware package. The diagnostic FIT has no OP-TEE.
The machine's BootROM replacement and 1 GiB/single-CPU configuration remain
synthetic.

`sh scripts/build-rk3539-uboot.sh --android32` builds the diagnostic BL33 in
`build/rk3539/android32/`. It changes only a temporary U-Boot source copy:
the zImage is marked ARM32, the kernel is entered at EL1, and SCTLR.UWXN is
cleared before entering AArch32. Repack the FIT using
`scripts/build-rk3539-atf-fit.py` and the same pinned SPL and BL31 inputs as
the existing RK3539 test. Install that FIT in a scratch copy's `uboot`
partition at LBA 0x4000; do not overwrite the original disk.

Run:

```sh
python3 scripts/test-rk3539-android32.py \
  --log /tmp/opencode/rk3539-android32.log \
  --trace /tmp/opencode/rk3539-android32.trace
```

The test reads the Android `boot` partition from eMMC, supplies the image's
Android command line plus emulator diagnostics, and boots its unmodified
kernel, ramdisk and DTB. It reports the second-stage-init checkpoint, not
Android boot completion. The base disk's `misc` requests recovery, but this
manual boot path explicitly loads the normal `boot` partition.

TF-A's SCMI clock calls write the modeled core and GPU PVTPLL register
windows. These are register-file stubs, not a clock simulation. The A55
DBGDIDR compatibility setting permits the 32-bit kernel's hardware-debug
discovery. One CPU and no OP-TEE are deliberate limitations; the guest logs
OP-TEE service failures, and media/graphics functionality is not established
by successful device probes or service starts.

The longer initial run formatted `/metadata` and `/data` inside the snapshot,
mounted the dynamic partitions, and reached Zygote, but then requested a reboot
because the Conscrypt APEX self-test executable was unavailable. `apexd`
reported timeouts waiting for device-mapper paths; `ueventd` reported some of
the corresponding events after those devices had been removed. This suggests
a possible scheduling or timing issue, but does not yet establish its cause.
`--icount` tests QEMU's instruction-counted virtual clock as a diagnostic
comparison; it changes neither the Android image nor its init/security policy.
Do not treat a clock-mode difference as proof of a correct hardware model.
The `--icount shift=auto` comparison also reached second-stage init and then
failed device-mapper path waits and rebooted with the same Conscrypt self-test
reason. Thus this comparison did not resolve the issue or identify its cause.
Log: `/tmp/opencode/rk3539-android-icount.log`.

The separate packaged-firmware experiment reaches vendor OP-TEE. Its first
secure abort is a 32-bit store at OP-TEE virtual address `0x0d000154`; walking
its EL1 page tables at the faulting instruction resolves it to physical
`0xfd9c0154`. The vendor OP-TEE image's own physical address table identifies
`0xfd9c0000` as `OTP_S_BASE` (table entry at binary offset `0x8f6f0`,
label at `0x7b15e`); `OTP_NS_BASE` is `0xfd9e0000`. The faulting routine
also explicitly maps these two addresses at OP-TEE PC `0x8417c8c`. This is
evidence of a missing secure OTP controller, not an RK3588 scramble-key block.
Its RK3539 register semantics and provisioned contents are not yet established.
Do not substitute guessed OTP, key, or entropy values merely to bypass the abort.

Further reverse-engineering: the OP-TEE register-offset table at binary
`0x93ef0` gives secure SBPI control `0x17c`, CS-valid `0x198`, command-valid
`0x2c`, command array `0x1000`, and interrupt status `0x2b8`. The routine at
`0x84168a8` waits for status bit 1 and clears it with `0xffff0002`. The setup
sequence at `0x8417d38` matches the SBPI transaction pattern in Rockchip's
published [RK3568 TF-A OTP driver](https://github.com/Heleguo/lede/commit/e5cb4be12097a84547e9e9ffba7bca0a6baa3b71), but register offsets differ; that driver is
supporting evidence, not an RK3539 specification. Before implementing this,
the SBPI read-data, ECC and one-time-programming semantics still need to be
recovered for a fully provisioned device.

RKQEMU now models both OTP banks for an **unprovisioned, read-only** virtual
device. The model implements the observed SBPI command sequences, data and
completion status, and the nonsecure user read path used by the DDR firmware.
The secure bank requires secure transactions. Provisioning, programming,
ECC faults, interrupts, and clock/reset gating are not modeled. Run the
nonsecure MMIO regression with `python3 scripts/test-rk3539-otp.py`.

With the new controller, a snapshot boot with the packaged FIT completes
the OTP initialization without an OTP error and moves to the next unmapped
peripheral. OP-TEE aborts at virtual `0x0ca206f0` (PC `0x8420a00`), which
its page tables map to physical `0xfd9406f0`. The packaged bootloader DTB
labels that window `crypto_s@fd940000`. See
`/tmp/opencode/rk3539-stock-otp-current.log`.

The secure RKCE model now implements version/context reads and the reset and
interrupt-enable registers used during probe. The register layout matches
Rockchip's `drivers/crypto/rockchip/rkce/rkce_reg.h` at `1f4f22caebc4`; the
context sizes also match the checks in the packaged OP-TEE. The version is a
generic RKCE family ID, not a measured RK3539 revision. This is not a crypto
datapath: algorithm capability bits are clear, and unimplemented accesses
fault instead of reporting successful crypto operations.

The next boot exposed the secure entropy block at `0xfd920000` (`TRNG_S_BASE`
in the packaged OP-TEE). The new model handles masked requests, W1C ready
status, and separate output banks backed by QEMU's guest random API. It
does not simulate oscillators or the physical DRNG. Stock OP-TEE then reaches
the RKCE key-ladder address register `KL_TO_CE_PADDR` (`0xfd940270`, virtual
`0x0ca20270`), where it still aborts. Its reset value and the linked key-ladder
interface need to be established; do not substitute a fabricated key or
invent successful transfers. See `/tmp/opencode/rk3539-stock-rng.log`.
Stock U-Boot is not yet reached.

The vendor OP-TEE memory table at binary offset `0x8f750` names
`0xfd930000` as `KEYLADDER_BASE`. The failing RKCE read supplies a
destination address to the routine at `0x84211d4`, which programs
key-ladder APB destination/data registers (`0x454`/`0x458`), then starts
and polls `0x450`. This is an actual key transfer, not just a probe.
The correct destination and transfer semantics are still needed.

Use the official `rockchip-linux/kernel` `develop-6.1` source at
`77168c8d5ab82399f65a80e9f807b50ba37cf483` as a reference (local sparse
checkout: `/tmp/opencode/rockchip-linux-kernel`). `rkce_reg.h` confirms the
key-ladder register offsets but does not give reset values or implement this
secure transfer. `drivers/nvmem/rockchip-otp.c` confirms the RK3538 nonsecure
bank offsets and plain W1C completion acknowledgement; the model also accepts
the masked acknowledgement observed in firmware.

`sh scripts/test-rk3539-secure-mmio.sh` runs a firmware-free check of RKCE
reset, RNG ready/data, and OTP completion from EL3. It also verifies that nonsecure
EL1 reads of RKCE, RKRNG, and secure OTP raise external aborts.

For bring-up only, `-global rk3539-rkce.synthetic-keylad=on` enables a
synthetic APB destination and internal key-word storage. The model handles
bounded word writes, clears, and reads from the virtual blank OTP array;
it does not derive keys, run ciphers, or establish real hardware reset values.
Do not use this mode for security validation. A snapshot run with the packaged
FIT (`/tmp/opencode/rk3539-stock-synthetic.log`) advances beyond the previous
RKCE fault and now stops at the key-reader write at physical `0xfd980000`
(virtual `0x0cc00000`, PC `0x84191fc`). The follow-up adds the observed
secure OTP user-start/address sequence and models the key-reader write as a
one-shot handoff to the synthetic ladder. The next snapshot run reaches
the firmware's crypto path, where OP-TEE takes a translation fault at `0x5`
(PC `0x841f87c`, a byte load through a null pointer). This is not another
unmapped MMIO register. See `/tmp/opencode/rk3539-stock-reader.log`.
Stock U-Boot is still not reached.

Read-only GDB breakpoints in the synthetic snapshot confirmed the cause of
that null pointer: the firmware's algorithm check reads `AES_VER` at PC
`0x8420890` and tests the ECB capability bit. RKQEMU returns zero because
its RKCE model has no cipher engine. The unsupported-path cleanup at
`0x841f728` clears the previously allocated descriptor and context pointers;
the caller nevertheless reaches `0x841f87c` with the descriptor pointer zero.
The next hardware milestone is real RKCE AES-ECB task-descriptor processing
with the virtual key slots, using the vendor `rkce_core.h`, `rkce_core.c` and
`rkce_reg.h` as references. Advertising ECB without implementing it is not a
fix. Reproduce with `python3 scripts/test-rk3539-android32.py --stock
--synthetic-keylad --log /tmp/opencode/rk3539-stock-reader.log` (without
`--synthetic-keylad` for the default machine).

Synthetic mode now executes single-descriptor, single-segment AES-ECB tasks
using QEMU's cipher backend, with RAM-only DMA and errors for unsupported
descriptors. The secure-MMIO test checks a known AES-128 ciphertext and
rejection of an invalid block length. In a packaged snapshot run, OP-TEE
submits the task at `0xfd940204` and proceeds to probe a second RKCE interface
in the key-ladder window. It stops at the version read `0xfd9306f0` (virtual
`0x0ca106f0`, PC `0x8420a00`); see `/tmp/opencode/rk3539-ecb-full.log`.
The default machine does not advertise AES-ECB.

Rockchip's `rkce_core.c` and `rkce_reg.h` specify the per-interface probe,
reset and descriptor registers. The synthetic key-ladder window now exposes
those registers with independent task and reset state from secure RKCE. The
firmware-free test checks a known AES result on both interfaces and verifies
that KLCE completion does not overwrite the secure interface's error status.

The packaged FIT now reaches vendor U-Boot **with synthetic mode enabled**.
U-Boot reads Android 14 metadata, selects recovery from the original `misc`,
and applies the DT overlay. The MMIO trace shows it completes an RK3538 OTP
read before writing `0x10000` to the legacy user-control offset `0x100`.
The nonsecure OTP model now accepts just that cleanup write, without aliasing
legacy read or programming registers.

The next U-Boot fault was at SARADC `0xfdda0004` (`T_PD_SOC` in Rockchip's
`drivers/iio/adc/rockchip_saradc.c`). The machine now models synchronous
single conversions, using the RV1126B fallback driver's v2 single-conversion
registers and SPI 195 from `rk3538.dtsi`. Inputs return synthetic full-scale
13-bit samples; continuous and DMA conversions are not modeled. The
firmware-free regression checks completion, channel selection and W1C.

With both fixes, the packaged snapshot reaches `Starting kernel ...`, Linux
6.1.157, `init second stage started!`, and the recovery process. First-stage
mounts are skipped in recovery mode. The run reports an invalid recovery
vbmeta header and later USB gadget setup errors. This confirms vendor kernel
handoff and recovery userspace, not verified normal Android boot. See
`/tmp/opencode/rk3539-saradc-stock-long.log`.

## Packaged normal boot (disposable overlay)

The supplied `misc` contains `boot-recovery` with `--wipe_all`. For this
specific repacked GPT image, clear only the 2048-byte bootloader message at
the start of `misc` (LBA `0x7000`) in a disposable overlay. Vendor U-Boot
then selects `boot` itself; no boot command, kernel arguments, or Android
verification settings are injected. The harness places guest writes in a
second temporary snapshot.

```sh
overlay=$(mktemp /tmp/opencode/rk3539-normal.XXXXXX.qcow2)
qemu-img create -f qcow2 -F raw -b "$PWD/build/rk3539/s13-stock-boot.img" "$overlay"
qemu-io -f qcow2 -c 'write -z 0xe00000 2048' "$overlay"
python3 scripts/test-rk3539-android32.py --stock --synthetic-keylad \
    --image "$overlay" --image-format qcow2 --timeout 330 \
    --log build/rk3539/s13-packaged-normal.log
```

The packaged 32-bit kernel mounts the logical partitions and starts second
stage. Before the GIC fix, it logged `GIC CPU mask not found`. GDB sampled
`irq_work_sync` while it waited for queued work; the GIC trace showed SGI 5
written with an empty target list (`0x00000005`) and never acknowledged.
Rockchip's pinned `drivers/irqchip/irq-gic.c` derives the list from banked
`GICD_ITARGETSR` for a multi-CPU DT. QEMU's single-interface GIC reads those
registers as zero. RK3539 now exposes four GIC interfaces as on the SoC,
with only CPU0 connected. The firmware-free MMIO test checks target readback
and nonsecure self-SGI delivery. A packaged run acknowledges SGI 5, passes
the early BoringSSL self-tests, starts KeyMint and the SurfaceFlinger
process, formats and mounts `/data`, and begins APEX activation
(`build/rk3539/s13-normal-gic-fixed.log`). Allow several minutes for a cold
snapshot: `/data` formatting issues many eMMC erase commands, and QEMU's
card model writes the erase pattern one sector at a time.

The 330-second run (`build/rk3539/s13-normal-extended.log`) confirms that
the packaged path also hits the diagnostic path's APEX failure: `apexd`
timed out waiting for device-mapper `by-uuid` paths, and 19 packages failed
activation, including ART and Conscrypt. `ueventd` subsequently reported
missing device-mapper minors. Zygote started but exited, and init rebooted
at about 228 seconds of guest time because the Conscrypt self-test binary
was absent. This was a guest-requested reboot, not a host timeout or kernel
panic. The next diagnostic is to correlate DM create/resume/remove ioctls
and kernel uevent emission with `ueventd` handling for one APEX UUID; the
serial log alone does not distinguish late delivery from failed processing.

For the follow-up trace, a local TCG plugin uses the packaged AArch32
kernel's recovered symbols to record DM create/load/resume/status/remove,
block `kobject_uevent_env` calls, and mapper symlink attempts. It runs on the
same snapshot with no guest modifications. Positive control: the trace
captures the logical `system` device's `add` and `change` events and a
symlink attempt using the UUID from its create ioctl. The built-in GDB
stub's register view is AArch64 on this CPU model, so the local plugin
reads the live AArch32 registers instead. Raw diagnostics:
`build/rk3539/s13-apex-traced-serial.log` and
`build/rk3539/s13-apex-events.log=on`.

The traced cold boot reproduced the Conscrypt failure. Its create UUID
was `f75ef72f-b892-4411-9c24-273728688b5d`. After loading the table for
`dm-36`, the kernel entered the add and change uevent calls. About 1.22 s
later (host monotonic clock), `apexd` removed the device after timing out
on the UUID path. The first traced status lookup by device number
(`253:36`) came about 2.00 s after removal; `ueventd` reported `ENXIO` and
no Conscrypt symlink attempt was recorded. Thus DM creation and table
resume are not the point of failure. The trace does not yet resolve
whether the delay was in netlink delivery, the consumer's queue, or
scheduling. A comparison uses `-icount shift=1` on the same snapshot,
with no guest changes (`build/rk3539/s13-apex-icount-serial.log`).
That run reached Conscrypt mount and 32 activated APEXes; the UUID symlink
was attempted while its device still existed, and `boringssl_self_test_apex32`
exited status 0. It did not complete Android boot within the 600 s host
timeout: SurfaceFlinger repeatedly received SIGABRT and its restart action
repeatedly killed Zygote. This is a diagnostic timing comparison, not a
fix or proof that real hardware would behave identically.
For a separate follow-up, the local trace source in
`build/rk3539/s13-apex-netlink-plugin.c` adds probes at kernel netlink
broadcast and the userspace datagram copy. Run it separately from the
clock comparison so host CPU contention cannot confound the timing.
In the netlink run, Conscrypt was `dm-36`: broadcasts and early datagram
copy probes occurred before its removal; later datagram copy probes and
DM status lookups by minor occurred after removal. The copy probe does not
identify its receiving process, so those early copies alone do not show
when `ueventd` received its own copy. This run overlapped the clock
comparison and therefore cannot establish uncontended latency.

The subsequent task-attributed trace (`build/rk3539/s13-task-events.log`,
local plugin source `build/rk3539/s13-apex-task-plugin.c`) identifies the
receiving task via the running AArch32 kernel's TPIDRURO current pointer
and recovered task `comm` at offset 0x770. In that run Conscrypt was again
`dm-36`. Its change broadcast occurred at host monotonic 451934737110 µs;
`ueventd` read its add event at 451937526384 µs, after `apexd` removed it
at 451935780744 µs. Other tasks read copies earlier. While its copy was
queued, `ueventd` processed a preceding stream of loop-device changes and
other block events; e.g. loop11 through loop26 were read before the DM
events. This establishes queue backlog, not yet why its handling is slow:
it may be single-CPU load, device emulation, or instrumentation overhead.
The plugin reads build-specific CPU offsets and is diagnostic only; its
timings should not be used as uninstrumented performance measurements.

The follow-up scheduler probe records switches into/out of `ueventd` and
attempts to wake it during the loop-event burst. The previous trace had
45 `ueventd` datagram reads from the loop11 change up to (but not including)
Conscrypt's add, including 16 loop changes. The pinned kernel's
`drivers/block/loop.c` explicitly emits `KOBJ_CHANGE` during loop setup,
so the loop events alone are not evidence of a model bug. Compare time
running versus off-CPU between those reads; wake attempts are hints, not
proof of a transition to runnable. Local artifacts:
`build/rk3539/s13-apex-sched-plugin.c`, `s13-sched-events.log`,
`s13-sched-serial.log`, and `s13-apex-sched-summary.py` (all under
`build/rk3539/`).

The scheduler run reproduced the failure. From Conscrypt's resume ioctl
to its first remove ioctl (997 ms host monotonic), `ueventd` was scheduled
in for 31 ms and out for 966 ms, with no traced wake attempts in that
window. Individual loop-event intervals typically included about 4 ms
of scheduled-in time, but some spent 330–402 ms off-CPU. `rcu_preempt`
and `kconsole` frequently ran immediately after it switched out; that
does not identify what ran for the whole off-CPU interval. The next
probe should record the outgoing task's scheduler state and the intervening
switches to distinguish runnable starvation from blocking. These are
instrumented host times, not a measurement of guest CPU cycles.
The next local run (`s13-state-events.log`, `s13-state-serial.log` and
`s13-apex-state-plugin.c`, all under `build/rk3539/`) records every guest
context switch for six host seconds from the Conscrypt table-load ioctl,
plus an unmodified snapshot of the outgoing listener's task structure.
Derive and independently validate the task-state offset against the
running binary before interpreting it; the vendor kernel's configuration
controls the size of the embedded `thread_info` structure.
The completed state trace attributes approximately 744 ms of the
1,004 ms between Conscrypt resume and removal to `kworker/0:1H`, 112 ms
to `apexd`, and 34 ms to `ueventd`, by summing host monotonic time between
successive guest context-switch callbacks. This is not guest CPU-time
accounting and can include host scheduling or instrumentation delays.
The likely task-state word at 0x208 was zero on each listener switch-out,
but its offset is not independently established yet, so it is not proof
that `ueventd` remained runnable. The following run adds `process_one_work`
entry probes for that high-priority worker and records the `work_struct`
callback (`build/rk3539/s13-apex-work-plugin.c`, `s13-work-events.log`).
The work callback probe has observed `blk_mq_run_work_fn` (0xc057ded4)
on `kworker/0:1H`; the pinned kernel uses that function to dispatch a block
hardware queue. This establishes a block-I/O workload, not its underlying
device or a defect in the eMMC model. The Conscrypt-window attribution
must be checked against the completed trace before drawing conclusions.
The completed work trace confirms that `blk_mq_run_work_fn` was the latest
work callback during approximately 830 ms of the 1,012 ms Conscrypt window
(`python3 build/rk3539/s13-work-summary.py build/rk3539/s13-work-events.log
/tmp/opencode/rk3539-vmlinux.elf`). The callback-entry attribution is not a
stack sample and uses instrumented host times. A further disposable boot
probes loop, DM and MMC queue entry points separately
(`build/rk3539/s13-apex-queue-plugin.c`, `s13-queue-events.log` and
`s13-queue-serial.log`) to identify the actual dispatch path.
One candidate to benchmark if MMC dispatch dominates: QEMU's `sd.c` CMD18
path calls `sd_blk_read` once per card block and returns one byte per bus
call; `sdhci.c` performs per-block transfers. This observation alone does
not establish the CPU bottleneck or justify a change. First correlate the
queue trace and measure a representative workload against an uninstrumented
baseline, while preserving card data and command semantics.
The queue-attributed run complicates the earlier worker hypothesis: nine
MMC queue calls appeared in the Conscrypt window, but the high-priority
worker accounted for only about 11 ms of its 1,125 ms. In that run the
context-switch intervals instead attributed 554 ms to `crash_dump32` and
390 ms to `surfaceflinger`. Therefore neither MMC nor the one earlier
dominant worker can be claimed as the sole cause. SurfaceFlinger repeatedly
aborts and its crash handling competes with `ueventd` on the sole CPU. A
local read-only syscall probe captures writes by those guest processes to
help identify the abort (`s13-apex-crash-plugin.c`, `s13-crash-events.log`
and `s13-crash-serial.log`, all in `build/rk3539/`). Guest logs may contain
guest data; treat these as local diagnostics.
The kernel-syscall probe observed `writev` calls but could not read the
user iovecs through the kernel's debug virtual-memory view; it did not
recover the abort message. The next diagnostic traces AArch32 SVC
instructions immediately before `writev` and reads buffers in user context
(`s13-userlog-plugin.c`, `s13-userlog-events.log`, `s13-userlog-serial.log`
in `build/rk3539/`). Its text filter is diagnostic, not proof that omitted
guest logs were absent.
The pre-SVC probe recovered the abort: SurfaceFlinger starts the threaded
SkiaGL RenderEngine, logs `no suitable EGLConfig found, trying a simpler
query`, then `no suitable EGLConfig found, giving up`. The guest debuggerd
reports that exact abort message and a stack rooted at
`SkiaGLRenderEngine::chooseEglConfig`. This establishes a graphics-stack
failure but does not yet establish why EGL cannot supply a configuration.
The vendor DT declares `arm,mali-valhall` at 0xfb000000; the RK3539 model
does not currently implement that GPU. It would be premature to claim that
absence is the proven cause without tracing the selected EGL backend. The
crash/restart loop competes with `ueventd`; the 32-APEX `-icount` result
shows it is not necessary for every failure of graphics initialization to
prevent APEX activation.

### Software and virtio graphics inventory

The unmodified guest already fails the Mali probe: its kernel logs product
ID 0, `Early device initialization failed error = -22`, and `mali: probe
of fb000000.gpu failed with error -22`. This does **not** cause a working
software fallback: the captured SurfaceFlinger abort is from that same
run. To inventory the supplied filesystem without mounting or changing the
disk, read the checksum-validated super metadata, copied its `system`,
`vendor`, `odm` and `product` linear extents to `/tmp/opencode/`, and
walked the ext4 filesystems read-only using pytsk3. Inventory output:
`build/rk3539/s13-egl-inventory.log`. Vendor `build.prop` explicitly sets
`ro.hardware.egl=mali`; `/vendor/lib/egl` contains only `libGLES_mali.so`.
The system contains EGL/GLES loader libraries in `/system/lib`, but no
`/system/lib/egl` directory, and the enumerated ext4 partitions contain
no filenames matching SwiftShader, swrast or Mesa. This is an inventory of
the listed partitions, not a proof that no software renderer can exist
inside a compressed APEX or in some other partition.

The compressed IKCONFIG extracted from the exact packaged 32-bit kernel
reports `# CONFIG_VIRTIO_MMIO is not set`, `# CONFIG_VIRTIO_PCI is not set`
and `# CONFIG_DRM_VIRTIO_GPU is not set`. Therefore adding a QEMU virtio
GPU is insufficient with this kernel, independently of the Android EGL/HAL
requirements. Do not infer software fallback merely from a failed Mali probe;
finding a suitable packaged EGL implementation (or obtaining permission for
guest-side changes) remains necessary.

### Headless serial shell

The packaged firmware starts the Android `console` service as the `shell`
user on `ttyFIQ0`. With the disposable normal-boot overlay above,
`-display none -serial stdio -monitor none -icount shift=1` and the
synthetic key ladder, a serial test sent `id` and
`getprop ro.build.version.release`. The guest returned `uid=2000(shell)`
and `14`. After `apexd: Activated 32 packages`, it accepted another command
and reported `init.svc.ueventd` as `running`. Full log:
`build/rk3539/s13-headless-console.log`. All guest writes remained in
QEMU's temporary snapshot. This proves an interactive headless shell, not
Android boot completion, working graphics, or verified boot; the
SurfaceFlinger restart loop still occurs and the device is orange.
In a second fresh-snapshot run, `boringssl_self_test_apex32` exited status
0 at guest time 214.9 s, after which the serial shell again returned
`uid=2000(shell)`. `getprop sys.boot_completed` was empty at the time of
the check. Evidence: `build/rk3539/s13-headless-console-post-selftest.log`.

### Software graphics experiment

A fresh snapshot of the packaged Android boot with `-icount shift=1`
reached the BoringSSL APEX self-test with status 0. Its shell found
`/dev/dri/card0`, `/dev/dri/renderD128`, and `card0-HDMI-A-1/status`
reported `connected`; this is detection, not a proven Android modeset or
UI. The console runs as uid 2000 and `su` is absent. Evidence:
`build/rk3539/s13-software-display-baseline.log`.

An exploratory 32-bit Android 34 SwiftShader build linked in
`/tmp/opencode/swiftshader-arm-build/libvk_swiftshader.so`. It uses
Android 14.0.0_r75 sources (SwiftShader commit
`07f12032dff80d37432e4655fd2dcb867d931ff0`) and NDK r26d. The stock CMake
path rejects Android, so the scratch checkout's CMake files were modified
to include Android Vulkan and AHardwareBuffer support and matching AOSP
headers; the build links against guest-extracted `libnativewindow.so` and
`libsync.so`. The resulting ARM ELF exports the Vulkan HAL `HMI` symbol,
but has not been loaded, runtime-tested, checked for HAL ABI/namespace
compatibility, or shown to render. This experimental Subzero backend also
differs from the Android platform's LLVM-backed build. ANGLE, guest staging,
SurfaceFlinger and compositor/allocator integration remain unfinished.
No PCI or guest image changes were needed for these observations.

An experimental guest-userspace overlay was then constructed without
changing the base image or verified-boot settings. In a copied vendor ext4
it substitutes `ro.hardware.egl=angle` and `ro.hardware.vulkan=pastel`,
replaces the Mali EGL library to make space, and installs the scratch
SwiftShader HAL plus a third-party ARM32 ANGLE build from the archived
ZalithLauncher commit `846bfafd0d9b95285e04a968d1f7dc4c96b85250`. The
prebuilt EGL and GLESv2 SHA256s are respectively
`347830ca1c38ac88d8823678057ae3ebe1ba15c65d64668f0807ab0bb4913a81` and
`eb1da48faa9bbad9eca5a6e1b12aad6205a4a164ca0e7d83afada09db04eb1fe`;
they are diagnostic inputs, not a verified source build. The modified
partition lives only in `/tmp/opencode/rk3539-software-test.qcow2`, and
each guest boot adds a further QEMU snapshot.

The initial HAL failed to load because its NDK build depended on
`libandroid.so`, unavailable in Android's vendor namespace
(`s13-software-egl-android.log`). In the scratch CMake checkout, dropping
SPIRV-Tools' unnecessary `android` link dependency allowed the HAL to
link against the guest's `libnativewindow.so` and `libsync.so`. A fresh
boot then ran an NDK ARM32 EGL pbuffer probe in the serial shell and
reported EGL 1.5, `ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device
(Subzero) ...))`, red pixel `255 0 0 255`, GL error 0, and exit status 0
(`build/rk3539/s13-software-egl-v2.log` and
`build/rk3539/s13-software-egl-v2-android.log`). The backend logs warnings
for unsupported queried Vulkan structures. This proves offscreen software
rendering, not SurfaceFlinger presentation, Android boot completion, or
correctness of the experimental binaries.

In a longer snapshot boot, SurfaceFlinger initialized that same SwiftShader
RenderEngine and connected the hardware composer display, but crashed with
SIGSEGV. Debuggerd located the fault in
`vk::VertexInputInterfaceState::initialize` dereferencing a null vertex
input state (`build/rk3539/s13-software-crash-android.log`). The supplied
SwiftShader advertised dynamic vertex input, for which Vulkan allows a null
pipeline vertex-input state. An experimental scratch-source change guards
the two `vertexInputState->flags` accesses in `src/Device/Context.cpp`.
With that change the first crash no longer appeared, but a subsequent run
repeatedly received SIGBUS/BUS_ADRALN on unaligned addresses in anonymous
ARM code called by `sw::DrawCall::processPixels` (symbolized return address
`0x31ddb0` in the unstripped experimental driver). The code is apparently
JIT-generated; the exact instruction and cause have not been verified.
Evidence: `build/rk3539/s13-software-ui-v3.log` and
`build/rk3539/s13-software-ui-v3-android.log`. APEX activation also timed
out during that crash loop. These runs do not establish a working UI;
the input property changes are confined to the disposable overlay.

Switching the scratch build to LLVM 16 instead of Subzero, while retaining
the dynamic vertex-input null guards, produced a 44 MB stripped ARM32
HAL. To fit it, `/recovery-from-boot.p` was removed **only in the copied
vendor partition**; the original and recovery partition remain untouched.
In the next instrumented snapshot boot SurfaceFlinger reported ANGLE on
`SwiftShader Device (LLVM 16.0.0)`, survived until guest time 301 s, and
the shell reported both SurfaceFlinger and Zygote `running`. All 32 APEX
packages activated and the APEX BoringSSL self-test exited 0. The check of
`sys.boot_completed` was empty. A QMP screendump of `hdmi` at that point
(`build/rk3539/s13-software-ui-llvm.ppm`) shows QEMU's `Display output is
not active` placeholder, **not Android UI**. Logs:
`build/rk3539/s13-software-ui-llvm.log` and
`build/rk3539/s13-software-ui-llvm-android.log`. This shows the earlier
crash did not recur in this run, not that software presentation works or
that the Subzero SIGBUS cause has been established.

The Android hardware composer reported a successful HDMI 1920x1080
modeset. Its ESmart0 control register read `0x00404001`: 32-bit RGB,
enabled, with red/blue swap (bit 14) set. The official Rockchip
`rockchip_vop2_reg.c` identifies that bit as `rb_swap`; the RK3539 scanout
had rejected it. The emulator now accepts that bit and swaps the red and
blue bytes in its copied framebuffer, leaving guest memory untouched.
After rebuilding, another disposable Android snapshot activated 32 APEX
packages and passed the BoringSSL self-test at 302 s. QMP's named `hdmi`
screendump (`build/rk3539/s13-software-hwc-rbswap.ppm`, PNG preview
`build/rk3539/s13-software-hwc-rbswap.png`) shows the colored Android boot
animation. SurfaceFlinger was running; this is not evidence of a completed
Android boot, responsive UI, or verified boot. The AppImage was rebuilt
and its Genbook demo self-exited rc=0. The standard HDMI make target
could not rebuild its prerequisite because `linux/rockchip-linux` is absent;
direct XRGB/XBGR KMS regressions using the existing rootfs both passed,
each verifying red and green 1920x1080 captures plus the page-flip event.
Logs: `/tmp/opencode/s13-kms-xrgb.log` and
`/tmp/opencode/s13-kms-xbgr.log`. The XBGR probe is compiled from
`scripts/rk3539-kms.c` with `-DRK3539_KMS_XBGR`.
`make test-rk3539-hdmi` now includes both formats when its normal kernel
and cross-toolchain prerequisites are available. A subsequent uninstrumented
fresh snapshot did not reproduce the APEX success: 15 packages timed out
waiting for their device-mapper devices, including Conscrypt, and init
requested `boringssl-self-check-failed` before the long-boot checkpoint.
Evidence: `build/rk3539/s13-software-longboot.log`. The source of the
timing-sensitive timeout remains unproven; no guest verification settings
or timeouts were changed.

On a fresh uninstrumented retry, 32 APEX packages activated and the
BoringSSL self-test passed, but `sys.boot_completed` remained empty through
four checks. At guest time 350 s the kernel reported an external abort in
`regmap_mmio_write32le`, with the faulting virtual mapping's PTE identifying
physical page `0xfdbc0000` and register offset `0xb0`; recursive faults then
ended in a stack-overflow panic and reset. The official Rockchip RK3538 DTS
identifies `0xfdbc0000` as the `rockchip,rk3538-macphy` syscon, currently
not mapped in the RK3539 model. The preceding log includes GMAC startup,
but the exact caller and required register semantics remain to be established
before implementing a model. Evidence:
`build/rk3539/s13-software-longboot-retry.log`. No completed boot or
interactive Android UI was established.

The official Rockchip `develop-6.1` `drivers/net/phy/rockchip-fephy.c`
identifies the faulting write exactly: `rockchip_fephy_enable_low_power_state`
writes `0xffff801f` to MACPHY offset `0xb0`. The fault register dump contains
that same value. The RK3539 machine now maps the DTS's 4 KiB MACPHY syscon
as a register stub; offsets `0xa0`, `0xb0`, and `0xb4` implement the hiword
write masks used by that driver, while offset `0xc0` accepts plain writes.
The zero version read is a stub default, not a verified hardware identity;
neither a functioning PHY nor network connectivity is claimed. The qtest
`python3 scripts/test-rk3539-macphy.py` passes. A new disposable-snapshot
Android boot is needed to determine whether this resolves the observed panic.

The subsequent snapshot boot passed the previous MACPHY fault and reached
`sys.boot_completed=1` at guest time 429.9 s; shell checks reported both
SurfaceFlinger and Zygote running. The captured HDMI frame at
`build/rk3539/s13-software-macphy.png` still shows the Android boot animation.
The harness stopped immediately after the first successful property check,
so launcher presentation and interactivity remain unverified. This single
successful run does not resolve intermittent APEX timeouts or establish
verified boot. Log: `build/rk3539/s13-software-macphy.log`.

A second fresh snapshot reached boot completion and was observed for another
120 guest seconds. Android reported `topResumedActivity` as
`com.example.staticistall2/com.lb.apk.MainActivity`; after a Home key event,
the HDMI screenshot `build/rk3539/s13-software-ui-observe.png` showed the
vendor's set-top-box initialization screen, with both app and app-addons
installation still marked "installing". The Home injection alone does not
prove input response or that installation is stuck. No launcher or interactive
UI is established. Log: `build/rk3539/s13-software-ui-observe.log`.

A further attempt to observe 600 seconds after boot completion reached
`sys.boot_completed=1`, but the harness's 1800-second host deadline ended
the run at guest time 602 s, before its installer checkpoint. This is a
harness timeout, not evidence that installation failed. Log:
`build/rk3539/s13-software-install-observe.log`.

The supplied `vbmeta` is reported as `OK_NOT_SIGNED`; vendor U-Boot reports
an unlocked device and passes `androidboot.verifiedbootstate=orange`.
Reaching normal userspace does not establish verified boot. The synthetic
key hardware is still required, and secondary CPUs are not emulated.
