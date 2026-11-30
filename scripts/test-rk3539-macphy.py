#!/usr/bin/env python3
"""Check the RK3539 MACPHY register stub and PHY control masks."""
import argparse
from pathlib import Path
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    root = Path(__file__).resolve().parent.parent
    parser.add_argument('--qemu', default=root / 'build/qemu/qemu-system-aarch64')
    args = parser.parse_args()
    commands = [
        ('readl 0xfdbc00fc', 0),  # No advertised version-1 PHY.
        ('writel 0xfdbc00b0 0xffff801f', None),
        ('readl 0xfdbc00b0', 0x801f),
        ('writel 0xfdbc00b0 0x00f000a0', None),
        ('readl 0xfdbc00b0', 0x80af),
        ('writel 0xfdbc00b4 0xffff1234', None),
        ('readl 0xfdbc00b4', 0x1234),
        ('writel 0xfdbc00c0 0x45', None),
        ('readl 0xfdbc00c0', 0x45),
    ]
    proc = subprocess.Popen(
        [str(args.qemu), '-M', 'rk3539', '-S', '-display', 'none',
         '-serial', 'none', '-monitor', 'none', '-qtest', 'stdio',
         '-qtest-log', '/dev/null'],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        for command, expected in commands:
            proc.stdin.write((command + '\n').encode())
            proc.stdin.flush()
            fields = proc.stdout.readline().decode().split()
            assert fields and fields[0] == 'OK', (command, fields)
            if expected is not None:
                assert int(fields[1], 16) == expected, (command, fields)
    finally:
        proc.terminate()
        proc.wait(timeout=5)
    print('PASS: RK3539 MACPHY stub and hiword-masked controls')


if __name__ == '__main__':
    main()
