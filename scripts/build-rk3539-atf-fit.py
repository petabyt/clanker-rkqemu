#!/usr/bin/env python3
"""Pack rkbin BL31 and an aligned BL33 into a vendor-SPL-loadable FIT."""
import argparse
import hashlib
import os
from pathlib import Path
import struct
import subprocess
import tempfile

BL31_SHA256 = '1ede220cb2663979253c1928ef845e1345bf559ee2eda5f510cfbe14985d998f'
SPL_SHA256 = '6ebbaa68737f4c02d0eea53e0ca9b83fa3e1b9f3e6ac286d6175cdfdf798ae41'


def image(name, kind, os_name=None, address=None):
    props = ''
    if os_name:
        props += f'os = "{os_name}";'
    if address is not None:
        props += f'load = <{address:#x}>; entry = <{address:#x}>;'
    return f'''{name} {{
        description = "{name}";
        data = /incbin/("{name}.bin");
        type = "{kind}";
        arch = "arm64";
        compression = "none";
        {props}
        hash {{ algo = "sha256"; }};
    }};'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mkimage', required=True, type=Path)
    parser.add_argument('--bl31', required=True, type=Path)
    parser.add_argument('--spl', required=True, type=Path)
    parser.add_argument('--bl33', required=True, type=Path,
                        help='raw payload linked at 0x200000, without an appended DTB')
    parser.add_argument('--dtb', type=Path, help='default: use the RK3538 SPL control DTB')
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    elf, spl, bl33 = (p.read_bytes() for p in (args.bl31, args.spl, args.bl33))
    if hashlib.sha256(elf).hexdigest() != BL31_SHA256:
        parser.error('expected unmodified rk3538_bl31_v1.04.elf')
    if hashlib.sha256(spl).hexdigest() != SPL_SHA256:
        parser.error('expected unmodified rk3538_spl_v1.02.bin')
    if not bl33:
        parser.error('empty BL33 payload')

    # Two PT_LOAD file ranges in the pinned ELF. BL31 initializes its own BSS.
    payloads = {'atf-1': elf[0x1000:0x1a1da], 'atf-2': elf[0x1b000:0x1cd9c]}
    offset = 0x355e0  # Embedded FDT in the pinned SPL.
    size = struct.unpack_from('>I', spl, offset + 4)[0]
    dtb = args.dtb.read_bytes() if args.dtb else spl[offset:offset + size]
    if len(dtb) < 40 or dtb[:4] != b'\xd0\x0d\xfe\xed':
        parser.error('expected a DTB for BL33')
    payloads['board-dtb'] = dtb
    # Vendor SPL appends the FDT directly after BL33 and reads it in place.
    payloads['uboot'] = bl33 + bytes(-len(bl33) % 8)
    images = [image('atf-1', 'firmware', 'arm-trusted-firmware', 0x40000),
              image('uboot', 'standalone', 'u-boot', 0x200000),
              image('board-dtb', 'flat_dt'),
              image('atf-2', 'firmware', 'arm-trusted-firmware', 0xfaff0000)]
    its = f'''/dts-v1/;
/ {{
    description = "RK3539 BL31 + BL33";
    #address-cells = <1>;
    images {{ {''.join(images)} }};
    configurations {{
        default = "conf";
        conf {{
            description = "RK3539";
            firmware = "atf-1";
            loadables = "uboot", "atf-2";
            fdt = "board-dtb";
        }};
    }};
}};
'''
    with tempfile.TemporaryDirectory(prefix='rk3539-atf-') as temp:
        directory = Path(temp)
        for name, content in payloads.items():
            (directory / f'{name}.bin').write_bytes(content)
        source = directory / 'atf.its'
        source.write_text(its)
        subprocess.run([args.mkimage.resolve(), '-f', source, '-E', '-B', '0x200',
                        args.output.resolve()], check=True,
                       env={**os.environ, 'SOURCE_DATE_EPOCH': '0'})


if __name__ == '__main__':
    main()
