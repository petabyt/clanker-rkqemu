#!/usr/bin/env python3
"""Check RK3588 PMU2 power and memory status using QEMU qtest."""
import subprocess
import sys

qemu = sys.argv[1] if len(sys.argv) > 1 else 'build/qemu/qemu-system-aarch64'
p = subprocess.Popen([qemu, '-M', 'rk3588', '-S', '-display', 'none',
                      '-serial', 'none', '-monitor', 'none', '-qtest', 'stdio',
                      '-qtest-log', '/dev/null'], stdin=subprocess.PIPE,
                     stdout=subprocess.PIPE, text=True)

def command(text):
    p.stdin.write(text + '\n')
    p.stdin.flush()
    line = p.stdout.readline().strip()
    if not line.startswith('OK'):
        raise RuntimeError(line)
    return line

def read(addr):
    return int(command(f'readl {addr:#x}').split()[1], 16)

def write(addr, value):
    command(f'writel {addr:#x} {value:#x}')

try:
    base = 0xfd8d0000
    # Control bit, repair bit, memory status register and bit.
    domains = [(0, 8, 7, 0, 16), (0, 11, 10, 0, 19),
               (1, 4, 19, 0, 28), (1, 13, 26, 1, 5)]
    for bank, bit, repair, mem_bank, mem_bit in domains:
        power = base + 0x814c + 4 * bank
        memory = base + 0x81a0 + 4 * bank
        status = base + 0x81f8 + 4 * mem_bank
        mask = 1 << bit
        assert read(base + 0x8290) & (1 << repair)
        write(power, mask << 16 | mask)
        assert not read(base + 0x8290) & (1 << repair)
        write(power, mask << 16)
        assert read(base + 0x8290) & (1 << repair)
        write(memory, mask << 16 | mask)
        assert read(status) & (1 << mem_bit)
        write(memory, mask << 16)
        assert not read(status) & (1 << mem_bit)
    print('PASS: PMU power and memory off/on status')
finally:
    p.terminate()
    p.wait(timeout=10)
