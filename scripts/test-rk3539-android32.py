#!/usr/bin/env python3
"""Boot the S13 packaged or diagnostic chain without modifying the disk."""
import argparse
import os
from pathlib import Path
import select
import subprocess
import time

ROOT = Path(__file__).resolve().parent.parent
BOOT = (b'mmc dev 0 && mmc read 0x10000000 0xb800 0x8684 && '
        b'setenv bootargs earlycon=uart8250,mmio32,0xfdc50000 '
        b'console=ttyFIQ0,1500000 nr_cpus=1 maxcpus=1 cpuidle.off=1 '
        b'firmware_class.path=/vendor/etc/firmware init=/init rootwait ro '
        b'loop.max_part=7 printk.devkmsg=on kvm-arm.mode=none '
        b'androidboot.console=ttyFIQ0 androidboot.wificountrycode=CN '
        b'androidboot.hardware=rk30board '
        b'androidboot.boot_devices=soc/fde10000.mmc '
        b'androidboot.selinux=permissive && '
        b'bootz 0x10000800 0x10b89000:0x116955 0x110b3000\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qemu', default=ROOT / 'build/qemu/qemu-system-aarch64')
    parser.add_argument('--image', type=Path)
    parser.add_argument('--image-format', choices=('raw', 'qcow2'), default='raw',
                        help='format of the explicit --image (default: raw)')
    parser.add_argument('--stock', action='store_true',
                        help='run the packaged FIT without injecting a U-Boot command')
    parser.add_argument('--synthetic-keylad', action='store_true',
                        help='enable synthetic secure key hardware for the packaged FIT')
    parser.add_argument('--log', type=Path, required=True)
    parser.add_argument('--trace', type=Path, help='capture QEMU exception trace')
    parser.add_argument('--icount', action='store_true',
                        help='use QEMU instruction-counted virtual time for diagnosis')
    parser.add_argument('--timeout', type=int, default=60)
    parser.add_argument('--ram-kernel', type=Path, help='preload an AArch32 zImage into RAM')
    parser.add_argument('--ram-initramfs', type=Path)
    parser.add_argument('--ram-dtb', type=Path)
    args = parser.parse_args()
    ram = (args.ram_kernel, args.ram_initramfs, args.ram_dtb)
    if any(ram) and (not all(ram) or args.stock):
        parser.error('RAM boot requires all three RAM files and the diagnostic U-Boot')
    if args.synthetic_keylad and not args.stock:
        parser.error('--synthetic-keylad requires --stock')
    if args.image is None:
        if args.image_format != 'raw':
            parser.error('--image-format qcow2 requires --image')
        name = 's13-stock-boot.img' if args.stock else 's13-android32-boot.img'
        args.image = ROOT / 'build/rk3539' / name
    image = str(args.image).replace(',', ',,')  # QEMU escapes commas in -drive values
    cmd = [str(args.qemu), '-M', 'rk3539', '-nographic', '-monitor', 'none',
           '-drive', f'if=none,id=emmc,format={args.image_format},snapshot=on,file={image}']
    if args.ram_kernel:
        for address, source in ((0x10000800, args.ram_kernel), (0x07000000, args.ram_initramfs),
                                (0x0a100000, args.ram_dtb)):
            path = str(source).replace(',', ',,')
            cmd += ['-device', f'loader,file={path},addr={address:#x},force-raw=on']
        boot = (f'setenv bootargs earlycon=uart8250,mmio32,0xfdc50000 '
                f'console=ttyFIQ0,1500000 rdinit=/init maxcpus=1 cpuidle.off=1; '
                f'bootz 0x10000800 0x07000000:{args.ram_initramfs.stat().st_size:x} 0x0a100000\n').encode()
    else:
        boot = BOOT
    if args.trace:
        cmd += ['-d', 'int,guest_errors', '-D', str(args.trace)]
    if args.icount:
        cmd += ['-icount', 'shift=auto']
    if args.synthetic_keylad:
        cmd += ['-global', 'rk3539-rkce.synthetic-keylad=on']
    failures = (b'Kernel panic', b'Synchronous Abort', b'sysetm reset',
                b'Core data-abort at address')
    out = bytearray()
    sent = False
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT) as proc:
        try:
            deadline = time.monotonic() + args.timeout
            while time.monotonic() < deadline:
                if select.select([proc.stdout], [], [], 0.1)[0]:
                    data = os.read(proc.stdout.fileno(), 16384)
                    if not data:
                        break
                    out.extend(data)
                if not args.stock and not sent and b'=> ' in out:
                    proc.stdin.write(boot)
                    proc.stdin.flush()
                    sent = True
                if (any(out.find(b'\n', pos) != -1 for marker in failures
                        if (pos := out.find(marker)) != -1) or
                        b'sys.boot_completed=1' in out or b'RK3539-ARM32-INIT' in out):
                    break
        finally:
            proc.terminate()
            proc.wait(timeout=5)
    args.log.write_bytes(out)
    for line in out.decode(errors='replace').splitlines():
        if any(marker in line for marker in (
                'Linux version', 'Machine model:', 'hw-breakpoint: found',
                'mpp-srv: probe success', 'Kernel panic', 'sysetm reset',
                'Primary CPU initializing', 'Core data-abort at address',
                'init first stage started', 'init second stage started',
                'FirstStageMount', 'Failed to mount required partitions',
                'ANDROID: reboot reason:', 'OK_NOT_SIGNED',
                'boringssl-self-check-failed')):
            print(line)
    if args.ram_kernel and b'RK3539-ARM32-INIT' in out and not any(m in out for m in failures):
        print('ARM32 RAM init reached; HDMI visibility not verified')
        return 0
    if b'init second stage started' in out and not any(m in out for m in failures):
        print('Android second-stage init checkpoint reached')
        if b'sys.boot_completed=1' not in out:
            print('Full Android boot not verified')
        return 0
    if b'init second stage started' in out:
        print(f'Android second-stage init reached, but a later failure occurred; full log: {args.log}')
    else:
        print(f'Android second-stage init not reached; full log: {args.log}')
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
