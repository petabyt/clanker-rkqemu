#!/usr/bin/env python3
"""Test DDR and receiver algorithms, not USB, with a disposable QEMU disk."""
import argparse
import hashlib
import importlib.util
from pathlib import Path
import struct
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('emmc_test', ROOT / 'scripts/test-rk3539-emmc.py')
emmc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(emmc)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qemu', type=Path, default=ROOT / 'build/qemu/qemu-system-aarch64')
    parser.add_argument('--mkimage', type=Path, default=ROOT / 'experiments/u-boot/tools/mkimage')
    parser.add_argument('--image', type=Path, default=ROOT / 'futo-bootloader/build/rk3539-ddr-led/receiver-qemu/receiver-qemu.bin')
    parser.add_argument('--stock', type=Path, default=ROOT / 'rk3538_ddr_1184MHz_v1.03.bin')
    args = parser.parse_args()
    payload = args.image.read_bytes()
    with tempfile.TemporaryDirectory(prefix='rk3539-receiver-qemu-') as temp:
        temp = Path(temp)
        idb, disk = temp / 'idb', temp / 'emmc.img'
        subprocess.run([str(args.mkimage), '-n', 'rk3568', '-T', 'rksd',
                        '-d', str(args.stock), str(idb)], check=True, stdout=subprocess.DEVNULL)
        # QEMU-only synthetic header: mkimage's rk3568 recipe refuses an image
        # over 0xf000 bytes. This is not a proven hardware BootROM format.
        header = bytearray(idb.read_bytes()[:2048])
        offset = struct.unpack_from('<H', header, 0x78)[0]
        size = (len(payload) + 511) // 512
        struct.pack_into('<H', header, 0x7a, size)
        padded = payload.ljust(size * 512, b'\0')
        header[0x140:0x160] = hashlib.sha256(padded).digest()
        header[0x600:0x620] = hashlib.sha256(header[:0x600]).digest()
        if header[:4] != b'RKNS' or offset * 512 < len(header):
            raise SystemExit('FAIL: unexpected source header')
        packed = bytes(header).ljust(offset * 512, b'\0') + padded
        with disk.open('wb') as f:
            f.seek(64 * 512)
            f.write(packed)
            f.truncate(16 * 1024 * 1024)
        output, trace = emmc.run_boot(args.qemu, disk, False, False, False, None, temp / 'trace')
        returned = emmc.RETURN.search(trace)
        if (not emmc.BANNER.search(output) or not emmc.DONE.search(output) or
                b'RK3539 RECEIVER ALGORITHMS PASS' not in output or
                b'RK3539 RECEIVER ALGORITHMS FAIL' in output or
                not returned or int(returned[1], 16) != 0 or b'Taking exception' in trace):
            raise SystemExit(f'FAIL:\n{output.decode(errors="replace")}\n{trace[-2000:].decode(errors="replace")}')
        print('DDR out; RK3539 RECEIVER ALGORITHMS PASS; BootROM return x0=0')
        print('PASS: QEMU receiver algorithms (USB takeover not tested)')


if __name__ == '__main__':
    main()
