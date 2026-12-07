#!/usr/bin/env python3
"""Compare stock and reverse-linked RK3538 DDR in the RK3539 QEMU model.

This creates disposable eMMC images; it does not alter the stock packer or disk.
"""
import argparse
import hashlib
import importlib.util
import json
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
    parser.add_argument('--stock', type=Path, default=ROOT / 'rk3538_ddr_1184MHz_v1.03.bin')
    parser.add_argument('--moved', type=Path, default=ROOT / 'futo-bootloader/ddr-relink/out/rk3538_ddr_1184MHz_v1.03/moved.bin')
    parser.add_argument('--original', type=Path, default=ROOT / 'futo-bootloader/ddr-relink/out/rk3538_ddr_1184MHz_v1.03/orig.bin')
    args = parser.parse_args()
    stock = args.stock.read_bytes()
    if hashlib.sha256(stock).hexdigest() != '2b1c5c381a7df2c1b7e744a8f36bb2cebf5658d1ffb8540f22ee80c1fcd8ce6b':
        parser.error('stock DDR does not match the v1.03 manifest')
    if args.original.read_bytes() != stock:
        parser.error('original-placement link is not byte-identical to stock')
    record = json.loads((ROOT / 'futo-bootloader/ddr-relink/verification/rk3538_ddr_1184MHz_v1.03.json').read_text())
    if hashlib.sha256(args.moved.read_bytes()).hexdigest() != record['moved_sha256']:
        parser.error('moved image does not match the verified regression record')
    with tempfile.TemporaryDirectory(prefix='rk3539-ddr-relink-') as temp:
        temp = Path(temp)
        outputs = []
        for label, blob in (('stock', args.stock), ('original link', args.original), ('moved', args.moved)):
            idb = temp / f'{label}.idb'
            subprocess.run([str(args.mkimage), '-n', 'rk3568', '-T', 'rksd',
                            '-d', str(blob), str(idb)], check=True, stdout=subprocess.DEVNULL)
            packed = idb.read_bytes()
            offset, size = struct.unpack_from('<HH', packed, 0x78)
            payload = blob.read_bytes()
            if packed[:4] != b'RKNS' or packed[offset * 512:(offset + size) * 512] != payload.ljust(size * 512, b'\0'):
                raise SystemExit(f'{label}: invalid or altered ID block payload')
            disk = temp / f'{label}.img'
            with disk.open('wb') as f:
                f.seek(64 * 512)
                f.write(packed)
                f.truncate(16 * 1024 * 1024)
            output, trace = emmc.run_boot(args.qemu, disk, False, False, False, None,
                                          temp / f'{label}.log')
            returned = emmc.RETURN.search(trace)
            if (not emmc.BANNER.search(output) or not emmc.DONE.search(output) or
                    not returned or int(returned[1], 16) != 0 or
                    emmc.FAILURE.search(output) or b'Taking exception' in trace):
                raise SystemExit(f'{label}: DDR did not return successfully:\n'
                                 f'{output.decode(errors="replace")}\n{trace[:2000].decode(errors="replace")}')
            # The shared harness stops as soon as it sees "out" and the CPU
            # trace; the trailing line ending may still be in the pipe.
            outputs.append(output.rstrip(b'\r\n'))
            print(f'{label}: DDR out; BootROM return x0=0')
        if any(output != outputs[0] for output in outputs[1:]):
            raise SystemExit('DDR serial output differs between stock, original link, and split placement')
        print('PASS: stock, original link and split-relocated DDR serial output identical')


if __name__ == '__main__':
    main()
