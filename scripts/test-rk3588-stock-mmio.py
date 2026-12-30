#!/usr/bin/env python3
"""Exercise the UART, SD/SDIO, EHCI and I2S DMA wiring on standard RKQEMU."""
import argparse
from pathlib import Path
import subprocess
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qemu', default='build/qemu/qemu-system-aarch64')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(dir='/tmp/opencode') as work:
        card = Path(work) / 'sd.img'
        with card.open('wb') as disk:
            disk.truncate(32 << 20)
        cmd = [args.qemu, '-M', 'rk3588', '-m', '512M', '-nodefaults', '-S',
               '-display', 'none', '-serial', 'none', '-monitor', 'none',
               '-drive', f'if=sd,format=raw,file={card}', '-snapshot',
               '-qtest', 'stdio', '-qtest-log', '/dev/null']
        registers = []
        uarts = [0xfd890000] + list(range(0xfeb40000, 0xfebc0001, 0x10000))
        for index, base in enumerate(uarts):
            registers.append((base + 0x1c, 0x40 + index))  # scratch register
        commands = [f'writel {addr:#x} {value:#x}' for addr, value in registers]
        # Start a finite WFP (I2S0 TX request 2), END program on DMAC2.
        # The register stub has no FIFO, so the channel must wait at WFP.
        commands += ['writel 0x1000000 0x00001032',
                     'writel 0xfed10d08 0x00a00000',  # DMAGO channel 0
                     'writel 0xfed10d0c 0x01000000',  # program address
                     'writel 0xfed10d04 0']
        write_count = len(commands)
        registers += [(base + 0x14, 0x60) for base in uarts]  # TX idle
        registers += [(0xfe2c0050, 0), (0xfe2d0050, 1)]  # card detect
        registers += [(0xfe2d006c, 0x5240270a)]  # SDIO host version
        registers += [(base, 0x01000020) for base in (0xfc800000, 0xfc880000)]
        commands += [f'readl {addr:#x}' for addr, _ in registers]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                text=True)
        try:
            proc.stdin.write('\n'.join(commands) + '\n')
            proc.stdin.flush()
            for _ in range(write_count):
                assert proc.stdout.readline().strip() == 'OK'
            for addr, want in registers:
                reply = proc.stdout.readline().split()
                assert len(reply) == 2 and reply[0] == 'OK' and int(reply[1], 16) == want, (
                    hex(addr), hex(want), reply)
            proc.stdin.write('readl 0xfed10100\n')
            proc.stdin.flush()
            reply = proc.stdout.readline().split()
            assert len(reply) == 2 and reply[0] == 'OK' and int(reply[1], 16) & 0xf == 7, reply
        finally:
            proc.terminate()
            proc.wait(timeout=10)
    print('PASS: all 10 UARTs, separate SD/SDIO card detect, both EHCI controllers, I2S0 TX DMA waits')


if __name__ == '__main__':
    main()
