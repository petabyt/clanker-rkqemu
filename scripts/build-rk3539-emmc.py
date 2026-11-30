#!/usr/bin/env python3
"""Pack the unmodified RK3538 DDR firmware into a raw QEMU eMMC image."""
import argparse
import hashlib
from pathlib import Path
import struct
import subprocess
import tempfile
import uuid
import zlib

ROOT = Path(__file__).resolve().parent.parent
SHA256 = '2b1c5c381a7df2c1b7e744a8f36bb2cebf5658d1ffb8540f22ee80c1fcd8ce6b'
SPL_SHA256 = '6ebbaa68737f4c02d0eea53e0ca9b83fa3e1b9f3e6ac286d6175cdfdf798ae41'
SECTOR, SECTORS, UBOOT_LBA = 512, 32768, 0x4000


def write_gpt(disk, fit, linux_fit, rootfs, sectors):
    """Create the uboot partition and optional Linux FIT and rootfs partitions."""
    entries = bytearray(128 * 128)
    linux_data = uuid.UUID('0fc63daf-8483-4772-8e79-3d69d8477de4').bytes_le
    last = sectors - 34
    linux_lba = SECTORS

    def partition(index, name, start, end, payload):
        if len(payload) > (end - start + 1) * SECTOR:
            raise SystemExit(f'Payload does not fit in the {name} partition')
        offset = index * 128
        struct.pack_into('<16s16sQQQ', entries, offset, linux_data,
                         uuid.UUID(int=index + 2).bytes_le, start, end, 0)
        label = name.encode('utf-16le')
        entries[offset + 56:offset + 56 + len(label)] = label

    partition(0, 'uboot', UBOOT_LBA, linux_lba - 1 if linux_fit else last, fit)
    if linux_fit:
        partition(1, 'linux', linux_lba, linux_lba + (len(linux_fit) - 1) // SECTOR,
                   linux_fit)
    if rootfs:
        # Align the ext4 partition to 1 MiB, after the sector-rounded FIT.
        root_lba = linux_lba + (len(linux_fit) + (1 << 20) - 1) // (1 << 20) * 2048
        partition(2, 'rootfs', root_lba, root_lba + (len(rootfs) - 1) // SECTOR, rootfs)
        if root_lba + (len(rootfs) - 1) // SECTOR > last:
            raise SystemExit('Root filesystem does not fit on the disk')

    def write(lba, data):
        disk.seek(lba * SECTOR)
        disk.write(data)

    mbr = bytearray(SECTOR)
    struct.pack_into('<B3sB3sII', mbr, 446, 0, b'\x00\x02\x00', 0xee,
                     b'\xff' * 3, 1, sectors - 1)
    mbr[510:512] = b'\x55\xaa'
    write(0, mbr)
    for here, peer, table in ((1, sectors - 1, 2), (sectors - 1, 1, sectors - 33)):
        header = bytearray(SECTOR)
        struct.pack_into('<8sIIIIQQQQ16sQIII', header, 0, b'EFI PART', 0x10000,
                         92, 0, 0, here, peer, 34, last, uuid.UUID(int=1).bytes_le,
                         table, 128, 128, zlib.crc32(entries))
        struct.pack_into('<I', header, 16, zlib.crc32(header[:92]))
        write(here, header)
        write(table, entries)
    write(UBOOT_LBA, fit)
    if linux_fit:
        write(linux_lba, linux_fit)
    if rootfs:
        write(root_lba, rootfs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('ddr', type=Path)
    parser.add_argument('--spl', type=Path, help='optional rk3538_spl_v1.02.bin')
    parser.add_argument('--fit', type=Path, help='FIT placed in a GPT uboot partition')
    parser.add_argument('--linux-fit', type=Path, help='optional FIT in a second GPT partition')
    parser.add_argument('--rootfs', type=Path, help='optional ext4 image in a third GPT partition')
    parser.add_argument('--mkimage', default=ROOT / 'experiments/u-boot/tools/mkimage')
    parser.add_argument('--output', type=Path, default=ROOT / 'build/rk3539/emmc.img')
    args = parser.parse_args()

    payload = args.ddr.read_bytes()
    if hashlib.sha256(payload).hexdigest() != SHA256:
        parser.error('expected unmodified rk3538_ddr_1184MHz_v1.03.bin')
    spl = args.spl.read_bytes() if args.spl else b''
    if args.spl and hashlib.sha256(spl).hexdigest() != SPL_SHA256:
        parser.error('expected unmodified rk3538_spl_v1.02.bin')
    if args.fit and not args.spl:
        parser.error('--fit requires --spl')
    fit = args.fit.read_bytes() if args.fit else None
    if fit is not None and not fit.startswith(b'\xd0\x0d\xfe\xed'):
        parser.error('--fit is not a FIT image')
    linux_fit = args.linux_fit.read_bytes() if args.linux_fit else None
    if linux_fit is not None and (fit is None or not linux_fit.startswith(b'\xd0\x0d\xfe\xed')):
        parser.error('--linux-fit requires --fit and must itself be a FIT image')
    sectors = 128 * 1024 * 1024 // SECTOR if linux_fit else SECTORS
    if linux_fit and len(linux_fit) > (sectors - SECTORS - 33) * SECTOR:
        parser.error('--linux-fit is too large for the disk')
    rootfs = args.rootfs.read_bytes() if args.rootfs else None
    if rootfs is not None and (not linux_fit or len(rootfs) % SECTOR or
                               rootfs[1080:1082] != b'\x53\xef'):
        parser.error('--rootfs requires --linux-fit and a sector-aligned ext4 image')

    with tempfile.TemporaryDirectory(prefix='rk3539-idb-') as temp:
        idb = Path(temp) / 'idbloader.img'
        # rk3568 selects the generic v2 container; it does not patch the blob.
        inputs = f'{args.ddr}:{args.spl}' if args.spl else str(args.ddr)
        subprocess.run([args.mkimage, '-n', 'rk3568', '-T', 'rksd',
                        '-d', inputs, idb], check=True)
        packed = idb.read_bytes()

    if len(packed) < 2048 or packed[:4] != b'RKNS':
        raise SystemExit('mkimage did not produce a Rockchip v2 image')
    end = 4
    for entry, name, expected in ((0x78, 'DDR', payload), (0xd0, 'SPL', spl)):
        offset, size = struct.unpack_from('<HH', packed, entry)
        data = packed[offset * 512:(offset + size) * 512]
        if (offset < end or len(data) != size * 512 or
                bool(size) != bool(expected) or not data.startswith(expected) or
                any(data[len(expected):])):
            raise SystemExit(f'mkimage changed or truncated the {name} payload')
        end = offset + size

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('wb') as disk:
        disk.seek(64 * 512)
        disk.write(packed)
        disk.truncate(sectors * SECTOR)
        if fit is not None:
            write_gpt(disk, fit, linux_fit, rootfs, sectors)
    print(f'Built {args.output} (DDR ID block at eMMC user-area LBA 64)')


if __name__ == '__main__':
    main()
