#!/usr/bin/env python3
"""Append the desktop init with a one-second post-desktop kmsg keepalive."""
import argparse
import gzip
from pathlib import Path
import stat

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--base', type=Path, required=True)
parser.add_argument('--init', type=Path, required=True)
parser.add_argument('--output', type=Path, required=True)
args = parser.parse_args()
init = args.init.read_text()
marker = 'echo "<3>DESKTOP-OK" > /dev/kmsg'
if init.count(marker) != 1:
    raise SystemExit('Expected exactly one desktop marker')
init = init.replace(marker, marker + '\n\t\t(while :; do printf "\\n" > /dev/kmsg; sleep 1; done) &')
archive = bytearray()
for name, mode, data in (('init', stat.S_IFREG | 0o755, init.encode()), ('TRAILER!!!', 0, b'')):
    encoded = name.encode() + b'\0'
    fields = (1, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(encoded), 0)
    archive.extend(b'070701' + ''.join(f'{value:08x}' for value in fields).encode())
    archive.extend(encoded)
    archive.extend(bytes(-len(archive) % 4))
    archive.extend(data)
    archive.extend(bytes(-len(archive) % 4))
args.output.write_bytes(args.base.read_bytes() + gzip.compress(archive, mtime=0))
