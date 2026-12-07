#!/usr/bin/env python3
"""Test the RK3539 board DDR callback with a synthetic eMMC BootROM."""
import argparse
import hashlib
import importlib.util
from pathlib import Path
import struct
import subprocess
import tempfile
import time
import os
import selectors

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('emmc', ROOT / 'scripts/test-rk3539-emmc.py')
emmc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(emmc)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qemu', type=Path, default=ROOT / 'build/qemu/qemu-system-aarch64')
    parser.add_argument('--mkimage', type=Path, default=ROOT / 'experiments/u-boot/tools/mkimage')
    parser.add_argument('--image', type=Path, default=ROOT / 'futo-bootloader/rk/rk3539-tv-stick.bin')
    parser.add_argument('--stock', type=Path, default=ROOT / 'rk3538_ddr_1184MHz_v1.03.bin')
    parser.add_argument('--el2', action='store_true', help='expect the QEMU-only EL2 payload instead of a BootROM return')
    args = parser.parse_args()
    if not args.el2:
        raise SystemExit('The standard board now enters the OTG loop; run '
                         'make test-rk3539-tv-stick-qemu in futo-bootloader/rk. '
                         'This script tests the separate --el2 image.')
    payload = args.image.read_bytes()
    with tempfile.TemporaryDirectory(prefix='rk3539-rk-startup-') as tmp:
        tmp = Path(tmp)
        idb, disk = tmp / 'idb', tmp / 'emmc.img'
        subprocess.run([str(args.mkimage), '-n', 'rk3568', '-T', 'rksd',
                        '-d', str(args.stock), str(idb)], check=True, stdout=subprocess.DEVNULL)
        # The QEMU substitute accepts a larger synthetic header than mkimage.
        header = bytearray(idb.read_bytes()[:2048])
        offset = struct.unpack_from('<H', header, 0x78)[0]
        size = (len(payload) + 511) // 512
        struct.pack_into('<H', header, 0x7a, size)
        padded = payload.ljust(size * 512, b'\0')
        header[0x140:0x160] = hashlib.sha256(padded).digest()
        header[0x600:0x620] = hashlib.sha256(header[:0x600]).digest()
        if header[:4] != b'RKNS' or offset * 512 < len(header):
            raise SystemExit('FAIL: unexpected source header')
        with disk.open('wb') as f:
            f.seek(64 * 512)
            f.write(bytes(header).ljust(offset * 512, b'\0') + padded)
            f.truncate(16 * 1024 * 1024)
        if args.el2:
            output = b''
            with subprocess.Popen(emmc.boot_command(args.qemu, disk), stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc, \
                    selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                deadline = time.monotonic() + 15
                try:
                    while time.monotonic() < deadline:
                        if selector.select(0.1):
                            chunk = os.read(proc.stdout.fileno(), 4096)
                            if not chunk:
                                break
                            output += chunk
                            if b'RK3539 FuPayload EL2 PSCI PRINT!\n' in output or b'RK3539 FuPayload FAILED' in output:
                                break
                finally:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
            if (not emmc.BANNER.search(output) or not emmc.DONE.search(output) or
                    b'RK3539 rk startup\n' not in output or b'RK3539 SRAM STACK OK\n' not in output or
                    b'RK3539 FuPayload EL2 PSCI PRINT!\n' not in output or
                    b'RK3539 FuPayload FAILED' in output):
                raise SystemExit(f'FAIL: EL2 payload not reached:\n{output.decode(errors="replace")}')
            print('DDR out; RK3539 rk startup; RK3539 FuPayload EL2 PSCI PRINT!')
            print('PASS: QEMU EL2 payload, PSCI_VERSION and both FuBoot print SMCs')
            return
        output, trace = emmc.run_boot(args.qemu, disk, False, False, False, None, tmp / 'trace')
        returned = emmc.RETURN.search(trace)
        if (not emmc.BANNER.search(output) or not emmc.DONE.search(output) or
                b'RK3539 rk startup\n' not in output or b'RK3539 SRAM STACK OK\n' not in output or not returned or
                int(returned[1], 16) != 0 or b'Taking exception' in trace):
            raise SystemExit(f'FAIL:\n{output.decode(errors="replace")}\n{trace[-2000:].decode(errors="replace")}')
        print('DDR out; RK3539 rk startup; SRAM STACK OK; synthetic BootROM return x0=0')
        print('PASS: board startup and direct FuBoot print calls (no USB or payload handoff)')


if __name__ == '__main__':
    main()
