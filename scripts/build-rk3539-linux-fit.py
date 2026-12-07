#!/usr/bin/env python3
"""Pack an uncompressed ARM64 Linux Image, DTB, and optional initramfs."""
import argparse
import os
from pathlib import Path
import subprocess
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('mkimage', 'kernel', 'dtb', 'output'):
        parser.add_argument(f'--{name}', type=Path, required=True)
    parser.add_argument('--initramfs', type=Path)
    parser.add_argument('--load-address', type=lambda x: int(x, 0), default=0x08000000)
    args = parser.parse_args()
    with args.kernel.open('rb') as kernel:
        kernel.seek(56)
        if kernel.read(4) != b'ARM\x64':
            parser.error('--kernel must be an uncompressed ARM64 Image')

    with tempfile.TemporaryDirectory(prefix='rk3539-linux-') as temp:
        directory = Path(temp)
        images = []
        for name, kind, path, extra in (
            ('kernel', 'kernel', args.kernel,
             f'os = "linux"; load = <{args.load_address:#x}>; entry = <{args.load_address:#x}>;'),
            ('ramdisk', 'ramdisk', args.initramfs, 'os = "linux";'),
            ('fdt', 'flat_dt', args.dtb, ''),
        ):
            if path is None:
                continue
            (directory / name).symlink_to(path.resolve(strict=True))
            images.append(f'''{name} {{
                description = "{name}";
                data = /incbin/("{name}");
                type = "{kind}";
                arch = "arm64";
                compression = "none";
                {extra}
                hash {{ algo = "sha256"; }};
            }};''')
        source = directory / 'linux.its'
        source.write_text(f'''/dts-v1/;
/ {{
    description = "QEMU RK3539 Linux and BusyBox";
    #address-cells = <1>;
    images {{ {''.join(images)} }};
    configurations {{
        default = "conf";
        conf {{
            description = "Linux {'with initramfs' if args.initramfs else 'with disk root'}";
            kernel = "kernel";
            {'ramdisk = "ramdisk";' if args.initramfs else ''}
            fdt = "fdt";
        }};
    }};
}};
''')
        subprocess.run([args.mkimage.resolve(), '-f', source, args.output.resolve()],
                       check=True, env={**os.environ, 'SOURCE_DATE_EPOCH': '0'})


if __name__ == '__main__':
    main()
