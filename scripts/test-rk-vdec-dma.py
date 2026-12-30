#!/usr/bin/env python3
"""Test VDEC0 DMA reads and error IRQ through real guest MMIO and page tables."""
import argparse
import json
from pathlib import Path
import socket
import subprocess
import tempfile
import time

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--qemu', default='build/qemu/qemu-system-aarch64')
parser.add_argument('--decode-idr', action='store_true',
                    help='compare a cropped 318x178 H.264 IDR with an FFmpeg NV12 reference')
parser.add_argument('--size', action='append', default=[], metavar='WIDTHxHEIGHT',
                    help='compare an additional multi-slice IDR at this size (repeatable)')
args = parser.parse_args()
sizes = (['318x178'] if args.decode_idr else []) + args.size
try:
    dimensions = [tuple(map(int, size.split('x'))) for size in sizes]
    if any(not (16 <= w <= 8192 and 16 <= h <= 8192 and not (w % 2 or h % 2))
           for w, h in dimensions):
        raise ValueError
except ValueError:
    parser.error('--size requires even WIDTHxHEIGHT dimensions in 16..8192')

with tempfile.TemporaryDirectory(prefix='rk-vdec-dma-', dir='/tmp/opencode') as tmp:
    tmp = Path(tmp)
    trace = tmp / 'trace.log'
    sockpath = tmp / 'qmp.sock'
    proc = subprocess.Popen([str(Path(args.qemu).resolve()), '-M', 'rk3588,vdec0-power=on',
                             '-S', '-display', 'none', '-serial', 'none', '-monitor', 'none',
                             '-qtest', 'stdio', '-qtest-log', '/dev/null',
                             '-qmp', f'unix:{sockpath},server=on,wait=off',
                             '-trace', 'rk3588_vdec_*', '-D', str(trace)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    sock = socket.socket(socket.AF_UNIX)
    sock.settimeout(10)
    try:
        for _ in range(100):
            if proc.poll() is not None:
                raise RuntimeError(proc.stderr.read())
            try:
                sock.connect(str(sockpath))
                break
            except (FileNotFoundError, ConnectionRefusedError):
                time.sleep(.05)
        else:
            raise RuntimeError('QMP socket did not become available')
        stream = sock.makefile('rwb', buffering=0)
        stream.readline()

        def qmp(command, arguments=None):
            stream.write((json.dumps({'execute': command, 'arguments': arguments or {}}) + '\n').encode())
            while True:
                reply = json.loads(stream.readline())
                if 'error' in reply:
                    raise RuntimeError(reply)
                if 'return' in reply:
                    return reply['return']

        irqs = {}

        def qtest(command):
            proc.stdin.write(command + '\n')
            proc.stdin.flush()
            reply = proc.stdout.readline().strip()
            while reply.startswith('IRQ '):
                _, level, num = reply.split()
                irqs[int(num)] = level == 'raise'
                reply = proc.stdout.readline().strip()
            if not reply.startswith('OK'):
                raise RuntimeError(f'{command}: {reply}')
            return reply[2:].strip()

        def write(addr, value):
            qtest(f'writel {addr:#x} {value:#x}')

        def read(addr):
            return int(qtest(f'readl {addr:#x}'), 16)

        qmp('qmp_capabilities')
        mmu, vdec = 0xfdc38700, 0xfdc38100
        devices = qmp('qom-list', {'path': '/machine/unattached'})
        dev = next(
            d['name'] for d in devices
            if d['type'] == 'child<rk3588-vdec-experimental>'
            and qmp('qom-get', {
                'path': f"/machine/unattached/{d['name']}/rk3588.vdec0[0]",
                'property': 'addr',
            }) == vdec
        )
        qtest(f'irq_intercept_out /machine/unattached/{dev} sysbus-irq')
        # IOVA 0x40000ff8 crosses two non-contiguous physical pages.
        root, table, page1, page2 = 0x01000000, 0x01001000, 0x02000000, 0x02100000
        iova = 0x40000ff8
        write(root + (iova >> 22) * 4, table | 1)
        write(table, page1 | 3)  # present, read-only
        write(table + 4, page2 | 3)
        write(page1 + 0xff8, 0x04030201)
        write(page1 + 0xffc, 0x08070605)
        write(page2, 0x0c0b0a09)
        write(page2 + 4, 0x100f0e0d)
        write(mmu, root)
        write(mmu + 8, 0)  # enable paging
        write(vdec + 0x200, iova)
        write(vdec + 0x40, 16)
        write(vdec + 0x28, 1)
        assert read(vdec + 0x380) == 0x13  # error + raw + IRQ, not READY
        assert irqs.get(0), 'decode error did not assert IRQ'
        write(vdec + 0x380, 0)
        assert not irqs.get(0), 'acknowledgement did not lower IRQ'
        # Deny the second page: DMA must fail, not use the physical IOVA.
        write(table + 4, page2 | 1)
        write(vdec + 0x28, 1)
        assert read(vdec + 0x380) == 0x13
        assert irqs.get(0)
        # Vendor driver asserts SOFTREST_EN, checks RESET_READY, clears status,
        # then checks BUS_IDLE. The VDEC reset must leave its IOMMU alone.
        write(vdec + 0x2c, 1 << 20)
        assert read(vdec + 0x380) == 1 << 9
        assert not irqs.get(0), 'soft reset did not lower IRQ'
        assert read(vdec + 0x200) == 0
        assert read(mmu) == root
        assert read(mmu + 4) & 1
        write(vdec + 0x380, 0)
        assert read(vdec + 0x380) == 0
        assert read(vdec + 0x440) & 1
        for index, (width, height) in enumerate(dimensions):
            size = f'{width}x{height}'
            clip, ref = tmp / 'idr.h264', tmp / 'ref.nv12'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i',
                            f'testsrc2=size={size}', '-frames:v', '1', '-c:v', 'libx264',
                            '-preset', 'ultrafast', '-tune', 'zerolatency', '-threads', '1',
                            '-x264-params', 'slices=4',
                            '-f', 'h264', str(clip)],
                           check=True)
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(clip), '-pix_fmt', 'nv12',
                            '-f', 'rawvideo', str(ref)], check=True)
            data = clip.read_bytes()
            src_phys, dst_phys = 0x02400000, 0x04000000
            stream_iova, dst_iova = 0x41000000, 0x44000000
            stride = (width + 15) & ~15
            y_size = stride * ((height + 15) & ~15)
            for va, pa, length in ((stream_iova, src_phys, len(data)),
                                   (dst_iova, dst_phys, y_size * 3 // 2)):
                for offset in range(0, length, 4096):
                    page = va + offset
                    directory = page >> 22
                    ptes = table + (directory - (iova >> 22)) * 4096
                    if offset == 0 or page % (4 * 1024 * 1024) == 0:
                        write(root + directory * 4, ptes | 1)
                    write(ptes + ((page >> 12) & 0x3ff) * 4, (pa + offset) | 7)
            for offset in range(0, len(data), 65536):
                chunk = data[offset:offset + 65536]
                qtest(f'write {src_phys + offset:#x} {len(chunk)} 0x{chunk.hex()}')
            write(vdec + 0x380, 0)
            for reg, value in ((0x24, 1), (0x40, len(data)), (0x48, stride // 16),
                               (0x4c, stride // 16), (0x50, y_size // 16),
                               (0x200, stream_iova), (0x208, dst_iova)):
                write(vdec + reg, value)
            if index == 0:
                # A valid IDR still cannot fit a short luma plane.
                write(vdec + 0x50, stride // 16)
                write(vdec + 0x28, 1)
                assert read(vdec + 0x380) == 0x13
                write(vdec + 0x380, 0)
                write(vdec + 0x50, y_size // 16)
            write(vdec + 0x28, 1)
            status = read(vdec + 0x380)
            if status != 0x7:
                qmp('quit')
                _, errors = proc.communicate(timeout=10)
                raise AssertionError(f'{size} IDR status {status:#x} after soft reset\n'
                                     f'{trace.read_text()}\n{errors}')
            expected = ref.read_bytes()
            actual = bytearray()
            for base, rows in ((dst_phys, height), (dst_phys + y_size, height // 2)):
                for y in range(rows):
                    actual.extend(bytes.fromhex(qtest(f'read {base + y * stride:#x} {width}')[2:]))
            assert actual == expected, 'VDEC NV12 does not match FFmpeg NV12 reference'
            print(f'PASS: {size} H.264 IDR, byte-exact NV12')
        qmp('system_reset')
        assert read(vdec + 0x380) == 0
        assert not irqs.get(0), 'reset did not lower IRQ'
        assert read(mmu) == 0
        assert not read(mmu + 4) & 1, 'reset left IOMMU paging enabled'
        qmp('quit')
        proc.wait(timeout=10)
        log = trace.read_text()
        assert 'iova=0x40000ff8 len=16 result=0 sum=136' in log, log
        assert 'iova=0x40000ff8 len=16 result=1 sum=0' in log, log
        print('PASS: VDEC DMA translation, error IRQ, vendor soft reset and system reset')
    finally:
        sock.close()
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)
