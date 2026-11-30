#!/usr/bin/env python3
"""Cold-boot the eMMC image and verify the DDR blob returns success."""
import argparse
import os
from pathlib import Path
import re
import selectors
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent
BANNER = re.compile(rb'DDR [^\r\n]+,fwver: v1\.03\r?\n')
DONE = re.compile(rb'^out\r?$', re.MULTILINE)
RETURN = re.compile(rb'^ PC=0*ffff0000 X00=([0-9a-f]+) ', re.MULTILINE)
SPL_ENTRY = re.compile(rb'^ PC=0*3d00000 ', re.MULTILINE)
SPL_BANNER = b'U-Boot SPL board init'
SPL_MODEL = b'Model: Rockchip RK3538 EVB board'
FIT_MARKERS = (b'Trying to boot from MMC1', b'Trying fit image at 0x4000 sector',
               b'## Checking atf-1', b'+ OK', b'RK3539 FIT probe')
ATF_MARKERS = (b'NOTICE:  BL31:', b'fwver: v1.04',
               b'BL31: Preparing for EL3 exit to normal world')
ATF_EXIT = b'Exception return from AArch64 EL3 to AArch64 EL2 PC 0x200000'
UBOOT_MARKER = b'\nRK3539_UBOOT_OK\r\n'
LINUX_BOOT = (b'mmc dev 0 && part start mmc 0 linux linux_lba && '
              b'part size mmc 0 linux linux_blocks && '
              b'mmc read 0x10000000 ${linux_lba} ${linux_blocks} && '
              b'setenv bootargs %s rdinit=/bin/busybox -- sh && bootm 0x10000000\n')
LINUX_REPLY = re.compile(rb'\nRK3539_BUSYBOX_OK\r?\naarch64\r?\n')
LINUX_FAILURE = re.compile(rb'Kernel panic|Internal error: Oops')
FAILURE = re.compile(rb'^(?:ERR|err:|error|OTP ERR|unknown device)', re.MULTILINE)


def boot_command(qemu, disk):
    return [qemu, '-M', 'rk3539', '-nographic', '-monitor', 'none',
            '-drive', f'if=none,id=emmc,format=raw,snapshot=on,file={disk}']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qemu', default=ROOT / 'build/qemu/qemu-system-aarch64')
    parser.add_argument('--image', type=Path, default=ROOT / 'build/rk3539/emmc.img')
    parser.add_argument('--spl', action='store_true', help='require the SPL board-init banner')
    parser.add_argument('--fit', action='store_true', help='require execution of the disk FIT probe')
    parser.add_argument('--atf', action='store_true', help='require BL31 to enter BL33 at EL2')
    parser.add_argument('--uboot', action='store_true', help='run a command at the U-Boot prompt')
    parser.add_argument('--linux', action='store_true', help='boot Linux from eMMC and test its BusyBox shell')
    parser.add_argument('--linux-console', default='console=ttyS0,115200 earlycon')
    parser.add_argument('--expect-machine', help='require this Linux device tree model')
    args = parser.parse_args()
    uboot = args.uboot or args.linux
    atf = args.atf or uboot
    fit = args.fit or atf
    spl = args.spl or fit

    with tempfile.TemporaryDirectory(prefix='rk3539-ddr-') as temp:
        log = Path(temp) / 'return.log'
        linux_command = LINUX_BOOT % args.linux_console.encode() if args.linux else None
        output, trace = run_boot(args.qemu, args.image, spl, fit, uboot, linux_command, log)
    banner, done, returned = BANNER.search(output), DONE.search(output), RETURN.search(trace)
    failed = not banner or not done or not returned or int(returned[1], 16) != 0
    if spl:
        entry = SPL_ENTRY.search(trace)
        failed = (failed or not entry or entry.start() <= returned.start() or
                  not (done.end() < output.find(SPL_BANNER) < output.find(SPL_MODEL)))
    if fit and not failed:
        pos = output.find(SPL_MODEL) + len(SPL_MODEL)
        markers = FIT_MARKERS
        if atf:
            markers = markers[:-1] + ATF_MARKERS + markers[-1:]
            failed = ATF_EXIT not in trace
        if uboot:
            markers = markers[:-1] + (b'\nU-Boot ', b'DRAM:  1 GiB', b'=> ')
            if args.linux:
                markers += (b'blocks read: OK', b'Starting kernel', b'Linux version')
                if args.expect_machine:
                    markers += (b'Machine model: ' + args.expect_machine.encode(),)
                markers += (b'Run /bin/busybox as init',)
                failed |= not LINUX_REPLY.search(output)
            else:
                markers += (UBOOT_MARKER,)
        for marker in markers:
            start = output.find(marker, pos)
            if start < 0:
                failed = True
                break
            pos = start + len(marker)
    diagnostics = output
    if atf:
        # Expected on this image: it contains no OP-TEE (BL32).
        diagnostics = diagnostics.replace(b'ERROR:   Error initializing runtime service opteed_fast', b'')
    # Linux normally takes SMCs, HVCs, interrupts and userspace exceptions.
    firmware_trace = trace.partition(ATF_EXIT)[0] if args.linux else trace
    if (failed or FAILURE.search(diagnostics) or b'Taking exception' in firmware_trace or
            (args.linux and LINUX_FAILURE.search(output))):
        raise SystemExit(f'FAIL: expected boot checkpoint was not reached:\n'
                         f'{output.decode(errors="replace")}\n'
                         f'{trace[:2000].decode(errors="replace")}')
    for line in output.decode(errors='replace').splitlines():
        if any(s in line for s in ('fwver:', 'ddrconf ', 'Size=', 'final freq')) or line == 'out':
            print(line)
    print('RK3539 BootROM return: x0=0')
    if spl:
        print(SPL_BANNER.decode())
        print(SPL_MODEL.decode())
    if fit:
        for line in output.decode(errors='replace').splitlines():
            if any(marker.decode() in line for marker in
                   FIT_MARKERS[:-2] + FIT_MARKERS[-1:] + ATF_MARKERS[2:]):
                print(line)
    if atf:
        print(ATF_EXIT.decode())
    if args.uboot:
        for line in output.decode(errors='replace').splitlines():
            if ((line.startswith('U-Boot ') and not line.startswith('U-Boot SPL')) or
                    line.startswith(('DRAM:', '=> ')) or line == 'RK3539_UBOOT_OK'):
                print(line)
    if args.linux:
        for line in output.decode(errors='replace').splitlines():
            if any(marker in line for marker in ('blocks read: OK', 'Starting kernel', 'Linux version', 'Machine model:',
                                                  'Run /bin/busybox as init')) or line in (
                    'RK3539_BUSYBOX_OK', 'aarch64'):
                print(line)

    with tempfile.TemporaryDirectory(prefix='rk3539-emmc-') as temp:
        blank = Path(temp) / 'blank.img'
        with blank.open('wb') as disk:
            disk.truncate(16 * 1024 * 1024)
        result = subprocess.run(boot_command(args.qemu, blank),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=10)
        if (result.returncode != 1 or BANNER.search(result.stdout) or
                b'no valid Rockchip v2 header' not in result.stdout):
            raise SystemExit(f'FAIL: blank eMMC was not rejected: {result.stdout!r}')

    result = ('booted Linux and ran a command in BusyBox' if args.linux else
              'ran a command in U-Boot' if args.uboot else
              'executed BL33 at EL2 via BL31' if atf else
              'executed the FIT probe' if fit else
              'reached SPL board init' if spl else 'DDR blob returned success')
    print(f'PASS: RK3539 {result} from eMMC; blank eMMC rejected')


def run_boot(qemu, image, spl, fit, uboot, linux_command, log):
    # The SPL test stops at board init, not at the later MMC bring-up.
    mask = 'cpu,int,guest_errors' if fit or not spl else 'cpu'
    addrs = '0xffff0000+4,0x03d00000+4' if spl else '0xffff0000+4'
    cmd = boot_command(qemu, image) + [
        '-d', mask, '-dfilter', addrs, '-D', log]
    output = b''
    with subprocess.Popen(cmd,
                          stdin=subprocess.PIPE if uboot else subprocess.DEVNULL,
                          stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT) as proc, \
            selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        deadline = time.monotonic() + (60 if linux_command else 10)
        sent = False
        shell_sent = False
        try:
            while (remaining := deadline - time.monotonic()) > 0:
                if selector.select(min(remaining, 0.05)):
                    chunk = os.read(proc.stdout.fileno(), 4096)
                    if not chunk:
                        break
                    output += chunk
                if uboot and not sent and b'=> ' in output:
                    proc.stdin.write(linux_command or b'echo RK3539_UBOOT_OK\n')
                    proc.stdin.flush()
                    sent = True
                if linux_command and sent and not shell_sent and b'# \x1b[6n' in output:
                    # Answer line editing's cursor-position query as a terminal would.
                    proc.stdin.write(b'\x1b[1;1Recho RK3539_BUSYBOX_OK; /bin/busybox uname -m\n')
                    proc.stdin.flush()
                    shell_sent = True
                if linux_command and LINUX_REPLY.search(output):
                    break
                if uboot and not linux_command and UBOOT_MARKER in output:
                    break
                if fit and not uboot and FIT_MARKERS[-1] in output:
                    break
                if spl and not fit and SPL_MODEL in output:
                    break
                if not spl and DONE.search(output) and log.exists() and RETURN.search(log.read_bytes()):
                    break
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    return output, log.read_bytes() if log.exists() else b''


if __name__ == '__main__':
    main()
