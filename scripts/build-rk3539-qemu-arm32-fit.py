#!/usr/bin/env python3
"""Repack an existing diagnostic TF-A FIT with a RAM-only ARM32 U-Boot."""
import argparse
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--original', type=Path, required=True)
parser.add_argument('--uboot', type=Path, required=True)
parser.add_argument('--dtb', type=Path, required=True)
parser.add_argument('--output', type=Path, required=True)
args = parser.parse_args()
tools = ROOT / 'experiments/u-boot/tools'
with tempfile.TemporaryDirectory(prefix='rk3539-arm32-fit-') as temp:
    path = Path(temp)
    for index, name in ((0, 'atf-1'), (3, 'atf-2')):
        subprocess.run([tools / 'dumpimage', '-T', 'flat_dt', '-p', str(index), '-o',
                        path / (name + '.bin'), args.original], check=True, stdout=subprocess.DEVNULL)
    image = args.uboot.read_bytes()
    (path / 'uboot.bin').write_bytes(image + bytes(-len(image) % 8))
    (path / 'board-dtb.bin').write_bytes(args.dtb.read_bytes())
    its = '''/dts-v1/;
/ { description = "RK3539 QEMU ARM32 RAM boot"; #address-cells = <1>;
 images {
  atf-1 { description = "atf-1"; data = /incbin/("atf-1.bin"); type = "firmware"; arch = "arm64"; os = "arm-trusted-firmware"; compression = "none"; load = <0x40000>; entry = <0x40000>; hash { algo = "sha256"; }; };
  uboot { description = "uboot"; data = /incbin/("uboot.bin"); type = "standalone"; arch = "arm64"; os = "u-boot"; compression = "none"; load = <0x200000>; entry = <0x200000>; hash { algo = "sha256"; }; };
  board-dtb { description = "board-dtb"; data = /incbin/("board-dtb.bin"); type = "flat_dt"; arch = "arm64"; compression = "none"; hash { algo = "sha256"; }; };
  atf-2 { description = "atf-2"; data = /incbin/("atf-2.bin"); type = "firmware"; arch = "arm64"; os = "arm-trusted-firmware"; compression = "none"; load = <0xfaff0000>; entry = <0xfaff0000>; hash { algo = "sha256"; }; };
 };
 configurations { default = "conf"; conf { description = "RK3539"; firmware = "atf-1"; loadables = "uboot", "atf-2"; fdt = "board-dtb"; }; };
};
'''
    source = path / 'fit.its'
    source.write_text(its)
    subprocess.run([tools / 'mkimage', '-f', source, '-E', '-B', '0x200', args.output.resolve()],
                   check=True, env={**os.environ, 'SOURCE_DATE_EPOCH': '0'})
