#!/usr/bin/env python3
"""Build a minimal ARM32 initramfs for a RAM-only kernel comparison."""
import argparse
from pathlib import Path
import stat

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--init', type=Path, required=True)
parser.add_argument('--output', type=Path, required=True)
parser.add_argument('--kms', type=Path, help='optional static ARM32 KMS test')
args = parser.parse_args()
archive = bytearray()
files = [('init', stat.S_IFREG | 0o755, args.init.read_bytes())]
if args.kms:
    files.append(('kms', stat.S_IFREG | 0o755, args.kms.read_bytes()))
files.append(('TRAILER!!!', 0, b''))
for name, mode, data in files:
    encoded = name.encode() + b'\0'
    fields = (1, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(encoded), 0)
    archive.extend(b'070701' + ''.join(f'{value:08x}' for value in fields).encode())
    archive.extend(encoded)
    archive.extend(bytes(-len(archive) % 4))
    archive.extend(data)
    archive.extend(bytes(-len(archive) % 4))
args.output.write_bytes(archive)
