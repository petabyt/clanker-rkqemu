#!/usr/bin/env python3
"""Extract the S13 Ultra RK3539 (rk3538) Android TV kernel from the firmware image.

Pipeline (documented in experiments/rk3539/tv-kernel/README.md):

  boot partition (GPT "boot") -> Android bootimg v2 -> ARM32 zImage
  -> legacy-LZ4 piggy (kernel's decompress_unlz4 archive format: a stream of
     [u32 block size][block] chunks, chunk sizes 0x184C2102 are separators)
  -> decompressed raw kernel image (banner + kallsyms + appended DTB)
  -> embedded IKCONFIG .config (CONFIG_IKCONFIG=y)

Everything is static analysis; the image file is opened read-only.
"""
import argparse
import struct
import sys
import zlib
from pathlib import Path


def gpt_partitions(f):
    f.seek(512)
    hdr = f.read(92)
    if hdr[:8] != b'EFI PART':
        raise ValueError('no GPT header')
    first, = struct.unpack('<Q', hdr[72:80])
    count, size = struct.unpack('<II', hdr[80:88])
    f.seek(first * 512)
    parts = []
    for _ in range(count):
        e = f.read(size)
        a, b = struct.unpack('<QQ', e[32:48])
        name = e[56:128].decode('utf-16-le').rstrip('\x00')
        if a == 0:
            break
        parts.append((name, a, b))
    return parts


def bootimg_components(img):
    magic, ks, ka, rs, ra, ss, sa, tags, pp, hv, osv = \
        struct.unpack('<8s10I', img[:48])
    if magic != b'ANDROID!':
        raise ValueError('not an Android boot image')
    comps = {}
    off = pp
    for name, size in (('kernel', ks), ('ramdisk', rs), ('second', ss)):
        comps[name] = img[off:off + size]
        off += ((size + pp - 1) // pp) * pp
    return comps


def decode_legacy_lz4(data):
    """Kernel lib/decompress_unlz4 archive format (zImage piggy)."""
    magic = struct.pack('<I', 0x184C2102)
    if not data.startswith(magic):
        raise ValueError('not a legacy-LZ4 piggy')
    p = 4
    out = bytearray()
    while p + 4 <= len(data):
        sz, = struct.unpack('<I', data[p:p + 4])
        p += 4
        if sz == 0x184C2102:
            continue
        if sz == 0 or p + sz > len(data):
            break
        chunk = data[p:p + sz]
        p += sz
        # every chunk except possibly the last inflates to 8 MiB
        try:
            out += lz4_block_decompress(chunk, 0x800000)
        except Exception:
            for n in (0x1000000, 0x400000, 0x200000, 0x100000,
                      0x80000, 0x40000):
                try:
                    out += lz4_block_decompress(chunk, n)
                    break
                except Exception:
                    pass
            else:
                raise ValueError('LZ4 block decode failed')
    return bytes(out)


def lz4_block_decompress(chunk, uncompressed_size):
    import lz4.block
    return lz4.block.decompress(chunk, uncompressed_size=uncompressed_size)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--image', type=Path, required=True,
                    help='raw eMMC image (GPT) containing the boot partition')
    ap.add_argument('--outdir', type=Path, required=True)
    ap.add_argument('--keep-boot', action='store_true',
                    help='also write the full boot partition copy')
    args = ap.parse_args()

    with open(args.image, 'rb') as f:
        parts = {name: (a, b) for name, a, b in gpt_partitions(f)}
        if 'boot' not in parts:
            raise ValueError('no boot partition')
        a, b = parts['boot']
        f.seek(a * 512)
        bootimg = f.read((b - a + 1) * 512)
    if args.keep_boot:
        args.outdir.joinpath('s13-bootimg.bin').write_bytes(bootimg)

    comps = bootimg_components(bootimg)
    zimage = comps['kernel']
    args.outdir.joinpath('s13-zImage.bin').write_bytes(zimage)
    print(f'zImage: {len(zimage)} bytes')

    blob = zimage
    magic = struct.pack('<I', 0x184C2102)
    lz4_at = blob.find(magic)
    if lz4_at < 0:
        raise ValueError('no legacy-LZ4 piggy found')
    raw = decode_legacy_lz4(blob[lz4_at:])
    args.outdir.joinpath('s13-vmlinux-decompressed.bin').write_bytes(raw)
    i = raw.find(b'Linux version')
    print(f'decompressed: {len(raw)} bytes; banner: {raw[i:i+100]!r}')

    j = raw.find(b'IKCFG_ST')
    if j >= 0:
        do = zlib.decompressobj(16 + zlib.MAX_WBITS)
        cfg = do.decompress(raw[j + 8:], 0) + do.flush()
        args.outdir.joinpath('s13-config.config').write_bytes(cfg)
        print(f'embedded config: {len(cfg)} bytes')
    return 0


if __name__ == '__main__':
    sys.exit(main())
