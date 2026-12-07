#!/usr/bin/env python3
"""Repeat the RK3539 gadget integration test without masking failures."""
import argparse
from pathlib import Path
import subprocess
import sys

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--runs', type=int, default=30)
parser.add_argument('--board', action='store_true', help='test the post-DDR board instead')
parser.add_argument('--package', type=Path, help='test this first-stage package')
args = parser.parse_args()
if args.runs < 1:
    parser.error('--runs must be positive')
if args.board and args.package:
    parser.error('--package requires the first-stage test')
test = Path(__file__).with_name('test-rk3539-usb-read.py')
mode = '--board' if args.board else '--first-stage'
for run in range(1, args.runs + 1):
    command = [sys.executable, str(test), mode]
    if args.package:
        command += ['--package', str(args.package)]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode:
        print(f'FAIL run {run}/{args.runs}\n{result.stdout}{result.stderr}', flush=True)
        sys.exit(result.returncode)
    print(f'PASS {run}/{args.runs}', flush=True)
