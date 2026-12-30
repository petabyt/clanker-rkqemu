#!/usr/bin/env python3
"""Build a QEMU-only v1.04 ELF with a separate diagnostic EL3 segment."""
import argparse
import hashlib
import struct
import subprocess
import tempfile
from pathlib import Path

root = Path(__file__).resolve().parent.parent
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--bl31', type=Path, required=True)
parser.add_argument('--output', type=Path, required=True)
parser.add_argument('--retain-gadget', type=Path, help='QEMU-only rig ELF, for direct resident gadget calls')
parser.add_argument('--rig-split-mapping', action='store_true', help='map rig text fafe4000..fafe9fff RX and state fafea000..fafecfff RW; verify ELF layout first')
parser.add_argument('--quiet-recovery', action='store_true', help='poll USB without enqueuing a recovery banner')
parser.add_argument('--serror-uart-diag', action='store_true', help='print pending-SError entry registers before the vendor handler')
parser.add_argument('--recovery-uart-check', action='store_true', help='print a UART marker on explicit recovery SMC')
parser.add_argument('--serror-recovery', action='store_true', help='route only non-secure recovery SMC past pending-SError handling')
args = parser.parse_args()
if args.rig_split_mapping and not args.retain_gadget:
    parser.error('--rig-split-mapping requires --retain-gadget')
if args.recovery_uart_check and not (args.serror_uart_diag and args.retain_gadget):
    parser.error('--recovery-uart-check requires --serror-uart-diag and --retain-gadget')
if args.serror_recovery and not (args.serror_uart_diag and args.retain_gadget):
    parser.error('--serror-recovery requires --serror-uart-diag and --retain-gadget')
data = bytearray(args.bl31.read_bytes())
if hashlib.sha256(data).hexdigest() != '1ede220cb2663979253c1928ef845e1345bf559ee2eda5f510cfbe14985d998f':
    parser.error('unexpected BL31 ELF')
if args.output.exists():
    parser.error('refusing to overwrite output')
symbols = {}
if args.retain_gadget:
    for line in subprocess.check_output(['aarch64-linux-gnu-nm', '-n', str(args.retain_gadget)], text=True).splitlines():
        fields = line.split()
        if len(fields) == 3 and fields[2] in ('rk3539_rig_usb_service', 'rk3539_usb_log_put'):
            symbols[fields[2]] = int(fields[0], 16)
    if len(symbols) != 2 or any(not 0xfafe4000 <= a < 0xfafeb000 for a in symbols.values()):
        parser.error('rig service symbols missing or outside diagnostic SRAM code window')
with tempfile.TemporaryDirectory(prefix='rk3539-elf-service-') as temp:
    obj, elf, binary = (Path(temp) / s for s in ('service.o', 'service.elf', 'service.bin'))
    subprocess.run(['aarch64-linux-gnu-as', '--defsym', f'KEEP_GADGET={int(bool(args.retain_gadget))}', '--defsym', f'QUIET_RECOVERY={int(args.quiet_recovery)}', '--defsym', f'SERROR_DIAG={int(args.serror_uart_diag)}', '--defsym', f'RECOVERY_UART_CHECK={int(args.recovery_uart_check)}', '--defsym', f'SERROR_RECOVERY={int(args.serror_recovery)}', '-o', str(obj), str(root / 'scripts/rk3539-bl31-elf-service.S')], check=True)
    subprocess.run(['aarch64-linux-gnu-ld', '-Ttext', '0x700000', '--defsym', 'bl31_exit=0x4ef74', '--defsym', 'bl31_serror=0x4e884',
                    '--defsym', 'bl31_fast=0x4e730', '--defsym', 'bl31_standard=0x4e738',
                    '--defsym', f'rk_usb_service={symbols.get("rk3539_rig_usb_service", 0)}',
                    '--defsym', f'rk_log_put={symbols.get("rk3539_usb_log_put", 0)}',
                    '-o', str(elf), str(obj)], check=True)
    subprocess.run(['aarch64-linux-gnu-objcopy', '-O', 'binary', str(elf), str(binary)], check=True)
    service = binary.read_bytes()
    if args.serror_uart_diag:
        service_symbols = subprocess.check_output(['aarch64-linux-gnu-nm', '-n', str(elf)], text=True)
        diagnostic = next(int(line.split()[0], 16) for line in service_symbols.splitlines()
                          if line.split()[-1] == 'serror_diagnostic')
    subprocess.run(['aarch64-linux-gnu-as', '--defsym', f'KEEP_GADGET={int(bool(args.retain_gadget))}', '--defsym', f'RIG_SPLIT_MAPPING={int(args.rig_split_mapping)}', '-o', str(obj), str(root / 'scripts/rk3539-bl31-elf-map.S')], check=True)
    subprocess.run(['aarch64-linux-gnu-ld', '-Ttext', '0x52f84', '--defsym', 'mmap_add_region=0x451cc',
                    '--defsym', 'mmap_add_platform=0x45200', '-o', str(elf), str(obj)], check=True)
    subprocess.run(['aarch64-linux-gnu-objcopy', '-O', 'binary', str(elf), str(binary)], check=True)
    mapping = binary.read_bytes()
phoff = struct.unpack_from('<Q', data, 32)[0]
phentsize, phnum = struct.unpack_from('<HH', data, 54)
assert phoff == 64 and phentsize == 56 and phnum == 3
new_phoff = phoff + phnum * phentsize
assert not any(data[new_phoff:new_phoff + phentsize])
assert struct.unpack_from('<I', data, 0x1000 + 0xe72c)[0] == 0x36f80060
if args.serror_uart_diag:
    assert struct.unpack_from('<I', data, 0x1000 + 0x12c20)[0] == 0x97ffef19
    delta = diagnostic - 0x52c20
    assert delta % 4 == 0 and -(1 << 27) <= delta < (1 << 27)
    struct.pack_into('<I', data, 0x1000 + 0x12c20, 0x94000000 | ((delta >> 2) & 0x3ffffff))
assert struct.unpack_from('<I', data, 0x1000 + 0x59f8)[0] == 0x97fffe02
assert len(mapping) <= 0x7c and not any(data[0x1000 + 0x12f84:0x1000 + 0x12f84 + len(mapping)])
struct.pack_into('<I', data, 0x1000 + 0x59f8, 0x94000000 | ((0x52f84 - 0x459f8) >> 2))
data[0x1000 + 0x12f84:0x1000 + 0x12f84 + len(mapping)] = mapping
struct.pack_into('<I', data, 0x1000 + 0xe72c, 0x14000000 | ((0x700000 - 0x4e72c) >> 2))
offset = (len(data) + 0xfff) & ~0xfff
data.extend(bytes(offset - len(data)))
data.extend(service)
struct.pack_into('<IIQQQQQQ', data, new_phoff, 1, 5, offset, 0x700000, 0x700000,
                 len(service), len(service), 0x1000)
struct.pack_into('<H', data, 56, phnum + 1)
args.output.write_bytes(data)
print(f'Created {args.output}: diagnostic RX segment at 0x700000, {len(service)} bytes')
print('QEMU-only: patched BL31 to add an RO executable EL3 mapping.')
