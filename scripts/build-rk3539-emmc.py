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


def write_gpt(disk, fit):
    """Create the vendor SPL's named uboot partition, with backup GPT."""
    entries = bytearray(128 * 128)
    linux_data = uuid.UUID('0fc63daf-8483-4772-8e79-3d69d8477de4').bytes_le
    last = SECTORS - 34
    if len(fit) > (last - UBOOT_LBA + 1) * SECTOR:
        raise SystemExit('FIT does not fit in the uboot partition')
    struct.pack_into('<16s16sQQQ', entries, 0, linux_data, uuid.UUID(int=2).bytes_le,
                     UBOOT_LBA, last, 0)
    entries[56:66] = 'uboot'.encode('utf-16le')

    def write(lba, data):
        disk.seek(lba * SECTOR)
        disk.write(data)

    mbr = bytearray(SECTOR)
    struct.pack_into('<B3sB3sII', mbr, 446, 0, b'\x00\x02\x00', 0xee,
                     b'\xff' * 3, 1, SECTORS - 1)
    mbr[510:512] = b'\x55\xaa'
    write(0, mbr)
    for here, peer, table in ((1, SECTORS - 1, 2), (SECTORS - 1, 1, SECTORS - 33)):
        header = bytearray(SECTOR)
        struct.pack_into('<8sIIIIQQQQ16sQIII', header, 0, b'EFI PART', 0x10000,
                         92, 0, 0, here, peer, 34, last, uuid.UUID(int=1).bytes_le,
                         table, 128, 128, zlib.crc32(entries))
        struct.pack_into('<I', header, 16, zlib.crc32(header[:92]))
        write(here, header)
        write(table, entries)
    write(UBOOT_LBA, fit)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('ddr', type=Path)
    parser.add_argument('--spl', type=Path, help='optional rk3538_spl_v1.02.bin')
    parser.add_argument('--fit', type=Path, help='FIT placed in a GPT uboot partition')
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
        disk.truncate(SECTORS * SECTOR)
        if fit is not None:
            write_gpt(disk, fit)
    print(f'Built {args.output} (DDR ID block at eMMC user-area LBA 64)')


if __name__ == '__main__':
    main()
