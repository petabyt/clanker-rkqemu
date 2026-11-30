#!/usr/bin/env python3
"""Repack the S13 Ultra Rockchip update package as a sparse raw eMMC disk.

The flashing loader is deliberately not installed as an eMMC ID block.
"""
import argparse
import re
import struct
import uuid
import zlib
from pathlib import Path

SECTOR = 512
LINUX_DATA = uuid.UUID('0fc63daf-8483-4772-8e79-3d69d8477de4').bytes_le
NAMESPACE = uuid.UUID('a72967c8-4ccc-4ae2-b165-e8006e848264')


def exact(f, n):
    data = f.read(n)
    if len(data) != n:
        raise ValueError('truncated input')
    return data


def copy_bytes(src, dst, n):
    while n:
        data = exact(src, min(n, 1024 * 1024))
        dst.write(data)
        n -= len(data)


def sparse_copy(src, dst, length, capacity):
    start = src.tell()
    magic, major, minor, file_hdr, chunk_hdr, block, blocks, count, checksum = \
        struct.unpack('<I4H4I', exact(src, 28))
    if magic != 0xed26ff3a or major != 1 or file_hdr < 28 or chunk_hdr < 12:
        raise ValueError('unsupported Android sparse header')
    if block == 0 or block % 4 or blocks * block > capacity:
        raise ValueError('sparse image exceeds partition or has invalid block size')
    src.seek(start + file_hdr)
    out_start = dst.tell()
    written = 0
    crc = 0
    zero = bytes(1024 * 1024)
    for _ in range(count):
        chunk_start = src.tell()
        kind, _, chunk_blocks, total = struct.unpack('<2H2I', exact(src, 12))
        if total < chunk_hdr or chunk_start + total > start + length:
            raise ValueError('invalid sparse chunk bounds')
        src.seek(chunk_start + chunk_hdr)
        size = chunk_blocks * block
        if written + size > blocks * block:
            raise ValueError('sparse chunks exceed declared output')
        payload = total - chunk_hdr
        if kind == 0xcac1:
            if payload != size:
                raise ValueError('invalid RAW chunk')
            remaining = size
            while remaining:
                data = exact(src, min(remaining, len(zero)))
                dst.write(data)
                crc = zlib.crc32(data, crc)
                remaining -= len(data)
        elif kind in (0xcac2, 0xcac3):
            if payload != (4 if kind == 0xcac2 else 0):
                raise ValueError('invalid FILL or DONT_CARE chunk')
            pattern = exact(src, 4) if kind == 0xcac2 else b'\0' * 4
            data = pattern * (len(zero) // 4)
            remaining = size
            while remaining:
                piece = data[:min(remaining, len(data))]
                if pattern == b'\0' * 4:
                    dst.seek(len(piece), 1)
                else:
                    dst.write(piece)
                crc = zlib.crc32(piece, crc)
                remaining -= len(piece)
        elif kind == 0xcac4:
            if payload != 4 or size or struct.unpack('<I', exact(src, 4))[0] != crc:
                raise ValueError('invalid sparse CRC chunk')
        else:
            raise ValueError(f'unknown sparse chunk {kind:#x}')
        written += size
        src.seek(chunk_start + total)
    if written != blocks * block or src.tell() != start + length:
        raise ValueError('sparse image length mismatch')
    if checksum and crc != checksum:
        raise ValueError('sparse image checksum mismatch')
    dst.seek(out_start + written)
    return written


def package(src):
    size = src.seek(0, 2)
    src.seek(0)
    header = exact(src, 102)
    if header[:4] != b'RKFW':
        raise ValueError('not an RKFW image')
    base, package_size = struct.unpack_from('<II', header, 0x21)
    if base + package_size > size:
        raise ValueError('RKAF package outside input')
    src.seek(base)
    hdr = exact(src, 0x8c)
    if hdr[:4] != b'RKAF':
        raise ValueError('missing RKAF header')
    count = struct.unpack_from('<I', hdr, 0x88)[0]
    if count > 100:
        raise ValueError('invalid package entry count')
    entries = {}
    for _ in range(count):
        entry = exact(src, 112)
        name = entry[:32].split(b'\0', 1)[0].decode('ascii')
        offset, lba, _, length = struct.unpack_from('<4I', entry, 96)
        if name in entries or offset + length > package_size:
            raise ValueError('duplicate or out-of-bounds package entry')
        entries[name] = (base + offset, lba, length)
    return entries


def partitions(src, entries, sectors):
    offset, _, length = entries['parameter']
    src.seek(offset)
    data = exact(src, length)
    if data[:4] != b'PARM':
        raise ValueError('invalid parameter image')
    param_len = struct.unpack_from('<I', data, 4)[0]
    text = data[8:8 + param_len].decode('ascii')
    match = re.search(r'^CMDLINE:.*?mtdparts=[^:]+:([^\r\n]+)', text, re.M)
    if not match:
        raise ValueError('missing partition map')
    result = []
    for item in match.group(1).split(','):
        m = re.fullmatch(r'(0x[0-9a-fA-F]+|-)@(0x[0-9a-fA-F]+)\(([^)]+)\)', item)
        if not m:
            raise ValueError(f'invalid partition: {item}')
        count, begin, name = m.groups()
        begin = int(begin, 16)
        count = sectors - 33 - begin if count == '-' else int(count, 16)
        name = name.removesuffix(':grow')
        if not count or begin < 34 or begin + count > sectors - 33:
            raise ValueError(f'partition {name} outside disk')
        if result and begin < result[-1][1] + result[-1][2]:
            raise ValueError(f'overlapping partition {name}')
        result.append((name, begin, count))
    return result


def write_gpt(dst, parts, sectors):
    entries = bytearray(128 * 128)
    for i, (name, start, length) in enumerate(parts):
        if i >= 128 or len(name.encode('utf-16le')) > 72:
            raise ValueError('too many partitions or partition name too long')
        off = i * 128
        struct.pack_into('<16s16sQQQ', entries, off, LINUX_DATA,
                         uuid.uuid5(NAMESPACE, name).bytes_le,
                         start, start + length - 1, 0)
        label = name.encode('utf-16le')
        entries[off + 56:off + 56 + len(label)] = label
    mbr = bytearray(SECTOR)
    struct.pack_into('<B3sB3sII', mbr, 446, 0, b'\0\2\0', 0xee,
                     b'\xff' * 3, 1, min(sectors - 1, 0xffffffff))
    mbr[510:512] = b'\x55\xaa'
    dst.seek(0)
    dst.write(mbr)
    for here, peer, table in ((1, sectors - 1, 2), (sectors - 1, 1, sectors - 33)):
        header = bytearray(SECTOR)
        struct.pack_into('<8sIIIIQQQQ16sQIII', header, 0, b'EFI PART', 0x10000,
                         92, 0, 0, here, peer, 34, sectors - 34,
                         uuid.uuid5(NAMESPACE, 'disk').bytes_le, table, 128, 128,
                         zlib.crc32(entries))
        struct.pack_into('<I', header, 16, zlib.crc32(header[:92]))
        dst.seek(here * SECTOR)
        dst.write(header)
        dst.seek(table * SECTOR)
        dst.write(entries)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('output', type=Path, help='new raw image; never overwritten')
    parser.add_argument('--size-gib', type=int, default=8,
                        help='disk capacity in GiB (default: 8)')
    args = parser.parse_args()
    if args.size_gib < 6:
        parser.error('disk must be at least 6 GiB')
    sectors = args.size_gib * 1024**3 // SECTOR
    with args.input.open('rb') as src:
        entries = package(src)
        parts = partitions(src, entries, sectors)
        part_names = {name for name, _, _ in parts}
        expected = set(entries) - {'package-file', 'bootloader', 'parameter'}
        if not expected <= part_names:
            raise ValueError(f'package entries missing partitions: {expected - part_names}')
        with args.output.open('xb') as dst:
            dst.truncate(sectors * SECTOR)
            write_gpt(dst, parts, sectors)
            for name, lba, count in parts:
                print(f'{name:14} LBA {lba:#x}, sectors {count:#x}', flush=True)
                if name not in entries:
                    continue
                offset, stored_lba, length = entries[name]
                if stored_lba != lba:
                    raise ValueError(f'{name}: package and parameter LBAs differ')
                src.seek(offset)
                magic = exact(src, min(4, length))
                src.seek(offset)
                dst.seek(lba * SECTOR)
                if magic == b'\x3a\xff\x26\xed':
                    expanded = sparse_copy(src, dst, length, count * SECTOR)
                    print(f'  expanded {length} bytes to {expanded} bytes', flush=True)
                else:
                    if length > count * SECTOR:
                        raise ValueError(f'{name}: image exceeds partition')
                    copy_bytes(src, dst, length)
    print('Built', args.output)
    print('No eMMC ID block installed; misc retains its packaged recovery request.')


if __name__ == '__main__':
    main()
