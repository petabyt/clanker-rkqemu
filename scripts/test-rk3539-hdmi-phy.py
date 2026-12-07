#!/usr/bin/env python3
"""Check that RK3538 post-PLL lock precedes TMDS driver enable."""
import argparse
from pathlib import Path
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    root = Path(__file__).resolve().parent.parent
    parser.add_argument('--qemu', default=root / 'build/qemu/qemu-system-aarch64')
    args = parser.parse_args()
    base = 0xfdb80000
    commands = [
        ('readl', 0xaf, 0, 0),
        ('writel', 0xab, 1, None),
        ('writel', 0xac, 10, None),
        ('writel', 0xaa, 1, None),
        ('readl', 0xaf, 0, 0),
        ('writel', 0xaa, 0x0e, None),
        ('readl', 0xb0, 0, 0),
        ('readl', 0xaf, 0, 1),
        ('writel', 0xb0, 4, None),
        ('readl', 0xaf, 0, 1),
        ('writel', 0xaa, 0x0f, None),
        ('readl', 0xaf, 0, 0),
    ]
    proc = subprocess.Popen(
        [str(args.qemu), '-M', 'rk3539', '-S', '-display', 'none',
         '-serial', 'none', '-monitor', 'none', '-qtest', 'stdio',
         '-qtest-log', '/dev/null'], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        for op, reg, value, expected in commands:
            command = f'{op} {base + reg * 4:#x}'
            if op == 'writel':
                command += f' {value:#x}'
            proc.stdin.write((command + '\n').encode())
            proc.stdin.flush()
            fields = proc.stdout.readline().decode().split()
            assert fields and fields[0] == 'OK', (command, fields)
            if expected is not None:
                assert int(fields[1], 16) == expected, (command, fields)
    finally:
        proc.terminate()
        proc.wait(timeout=5)
    print('PASS: RK3539 post-PLL lock is independent of TMDS driver enable')


if __name__ == '__main__':
    main()
