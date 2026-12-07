#!/usr/bin/env python3
"""Prepare a diagnostic vendor BL33; this does not prove safe hardware boot."""
import argparse
import hashlib
from pathlib import Path
import subprocess
import tempfile

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--uboot', type=Path, required=True)
parser.add_argument('--dtb', type=Path, required=True)
parser.add_argument('--output', type=Path, required=True)
parser.add_argument('--initramfs-size', type=int, help='use booti with the RAM initramfs size')
parser.add_argument('--arm32', action='store_true', help='use bootz for an AArch32 zImage')
args = parser.parse_args()
uboot = args.uboot.read_bytes()
dtb = args.dtb.read_bytes()
if hashlib.sha256(uboot).hexdigest() != '490a14e6657458fc9ae74ac4a23d7acf898223df02695798a9a6cf055d7df72d':
    raise SystemExit('Unexpected stock U-Boot')
if hashlib.sha256(dtb).hexdigest() != '1068d9979d9e37c05c0b7e077b7762542b70323b6e9d541523b5eb6b584a5505':
    raise SystemExit('Unexpected stock U-Boot DTB')

def replace_env(image, old, new):
    old, new = old.encode(), new.encode()
    if image.count(old + b'\0') != 1 or len(new) > len(old):
        raise SystemExit('Unexpected environment layout')
    return image.replace(old + b'\0', new.ljust(len(old), b' ') + b'\0')

if args.arm32 and not args.initramfs_size:
    raise SystemExit('--arm32 requires --initramfs-size')
kernel_address = '10000800' if args.arm32 else '2000000'
bootcmd = (f'bootcmd={"bootz" if args.arm32 else "booti"} {kernel_address} 7000000:{args.initramfs_size:x} a100000'
           if args.initramfs_size else 'bootcmd=bootm 0x10000000')
uboot = replace_env(uboot, 'bootcmd=boot_android ${devtype} ${devnum};boot_fit;run distro_bootcmd;', bootcmd)
uboot = replace_env(uboot, 'boot_targets=mmc1 mmc0 nvme scsi usb pxe dhcp spi',
                    'bootargs=rdinit=/init maxcpus=1 console=ttyS0')
with tempfile.TemporaryDirectory() as directory:
    control = Path(directory) / 'control.dtb'
    control.write_bytes(dtb)
    for node in ('/soc/mmc@fde10000', '/soc/spi@fde20000', '/soc/nand-controller@fde30000',
                 '/soc/usb2-phy@fdba0000'):
        subprocess.run(['fdtput', '-t', 's', str(control), node, 'status', 'disabled'], check=True)
    dtb = control.read_bytes()
args.output.write_bytes(uboot + bytes(-len(uboot) % 8) + dtb)
print('Prepared vendor BL33 with RAM boot command and disabled storage/USB PHY nodes.')
print('Hardware safety and any non-DT early storage accesses remain unverified.')
