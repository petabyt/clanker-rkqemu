#!/usr/bin/env python3
"""Exercise the RK3539 nonsecure OTP controller without a firmware image."""
import argparse
import os
from pathlib import Path
import select
import subprocess
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    root = Path(__file__).resolve().parent.parent
    parser.add_argument('--qemu', default=root / 'build/qemu/qemu-system-aarch64')
    args = parser.parse_args()
    base = 0xfd9e0000
    commands = []
    expected = []

    def write(off, value):
        commands.append(f'writel {base + off:#x} {value:#x}')
        expected.append(None)

    def read(off, value):
        commands.append(f'readl {base + off:#x}')
        expected.append(value)

    def sbpi(*data):
        write(0x2c0, 0xffff0000 | (len(data) - 1))
        for i, byte in enumerate(data):
            write(0x1000 + 4 * i, byte)
        write(0x1f8, 0x10001)

    read(0x16c, 0)
    write(0xac, 0x10001)  # No completion before user mode is enabled.
    read(0x16c, 0)
    write(0xe4, 0x10001)
    write(0x1d8, 0xffff0007)
    write(0xac, 0x10001)
    read(0x16c, 4)
    read(0x2d8, 0)
    write(0x16c, 4)  # Plain W1C used by the Rockchip Linux driver.
    read(0x16c, 0)
    write(0x100, 0x10000)  # Packaged U-Boot exits via the legacy offset.
    read(0xe4, 0)
    write(0xac, 0x10001)
    read(0x16c, 0)

    sbpi(0xfc, 0, 0)  # Secure word address must not complete on this bank.
    read(0x16c, 0)
    sbpi(0xfc, 0xa0, 1)
    read(0x16c, 2)
    write(0x16c, 0xffff0002)
    sbpi(0, 0, 0x40, 0x40, 0, 2, 0x80, 0x81)
    read(0x16c, 2)
    read(0x2020, 0)
    read(0x2024, 0)
    write(0x16c, 0xffff0002)
    sbpi(0xff, 0xff)  # Unknown transactions must not report completion.
    read(0x16c, 0)

    with subprocess.Popen(
        [str(args.qemu), '-M', 'rk3539', '-S', '-display', 'none',
         '-serial', 'none', '-monitor', 'none', '-qtest', 'stdio',
         '-qtest-log', '/dev/null'],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        try:
            proc.stdin.write(('\n'.join(commands) + '\n').encode())
            proc.stdin.flush()
            output = bytearray()
            deadline = time.monotonic() + 10
            while output.count(b'\n') < len(commands):
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([proc.stdout], [], [], remaining)[0]:
                    raise TimeoutError('QEMU did not complete OTP transactions')
                data = os.read(proc.stdout.fileno(), 4096)
                if not data:
                    break
                output.extend(data)
        finally:
            proc.terminate()
            proc.wait(timeout=5)
    replies = output.decode().splitlines()
    if len(replies) != len(commands):
        raise AssertionError(replies)
    for cmd, reply, value in zip(commands, replies, expected):
        fields = reply.split()
        assert fields and fields[0] == 'OK', (cmd, reply)
        if value is not None:
            assert int(fields[1], 16) == value, (cmd, reply, value)
    print('PASS: RK3539 nonsecure OTP read, completion, clear, and bank bounds')


if __name__ == '__main__':
    main()
