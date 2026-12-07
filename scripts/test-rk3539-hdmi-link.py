#!/usr/bin/env python3
"""Check the stock boot logo and link-off blanking on a disposable snapshot."""
import argparse
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import tempfile
import time


def connect(path):
    sock = socket.socket(socket.AF_UNIX)
    sock.settimeout(10)
    sock.connect(str(path))
    return sock, sock.makefile('rwb', buffering=0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qemu', default='build/qemu/qemu-system-aarch64')
    parser.add_argument('--image', default='rk3539-android-software.qcow2')
    parser.add_argument('--timeout', type=int, default=180)
    parser.add_argument('--hdmi-sink', action='store_true')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='rk3539-link-') as temp:
        tmp = Path(temp)
        qmp_path, qt_path, image = tmp / 'qmp', tmp / 'qtest', tmp / 'screen.ppm'
        disk = str(Path(args.image).resolve()).replace(',', ',,')
        cmd = [args.qemu, '-M', 'rk3539', '-display', 'none', '-serial', 'stdio',
               '-monitor', 'none', '-qmp', f'unix:{qmp_path},server=on,wait=off',
               '-qtest', f'unix:{qt_path},server=on,wait=off', '-qtest-log', '/dev/null',
               '-drive', f'if=none,id=emmc,format=qcow2,snapshot=on,file={disk}',
               '-global', 'rk3539-rkce.synthetic-keylad=on', '-icount', 'shift=1']
        if args.hdmi_sink:
            cmd += ['-global', 'rk3588-dw-hdmi-qp.hdmi-sink=on']
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT)
        try:
            output = bytearray()
            deadline = time.monotonic() + args.timeout
            while b'hdmi plugin ,skip tve' not in output and time.monotonic() < deadline:
                if select.select([proc.stdout], [], [], 0.2)[0]:
                    data = os.read(proc.stdout.fileno(), 16384)
                    if not data:
                        break
                    output.extend(data)
            assert b'hdmi plugin ,skip tve' in output, output[-4000:].decode(errors='replace')
            assert b'Post PLL unlock' not in output, 'bootloader post-PLL lock failed'
            with connect(qmp_path)[0] as qs, connect(qt_path)[0] as ts:
                qmp, qt = qs.makefile('rwb', buffering=0), ts.makefile('rwb', buffering=0)
                assert 'QMP' in json.loads(qmp.readline())

                def request(command, arguments=None):
                    msg = {'execute': command}
                    if arguments is not None:
                        msg['arguments'] = arguments
                    qmp.write((json.dumps(msg) + '\n').encode())
                    while True:
                        reply = json.loads(qmp.readline())
                        if 'event' not in reply:
                            assert 'return' in reply, reply
                            return reply['return']

                def test(command):
                    qt.write((command + '\n').encode())
                    reply = qt.readline().decode().split()
                    assert reply and reply[0] == 'OK', (command, reply)
                    return int(reply[1], 16) if len(reply) > 1 else None

                def screenshot():
                    request('screendump', {'filename': str(image), 'device': 'hdmi'})
                    return image.read_bytes()

                request('qmp_capabilities')
                for _ in range(50):
                    original = screenshot()
                    if original.startswith(b'P6\n1920 1080\n255\n'):
                        break
                    time.sleep(0.1)
                addresses = (0xfdbe0304, 0xfdb00044, 0xfdb80280, 0xfdb802a8,
                             0xfdb802ac, 0xfdb802b0, 0xfdb802c0, 0xfdb802c8,
                             0xfdb802f8, 0xfdb80008, 0xfdbe0c00,
                             0xfdbe1810, 0xfdbe1814, 0xfdbe181c,
                             0xfdbe1820, 0xfdbe1824, 0xfdbe1828)
                state = {hex(a): hex(test(f'readl {a:#x}')) for a in addresses}
                assert original.startswith(b'P6\n1920 1080\n255\n'), (original[:60], state)
                assert len(set(original[-1920 * 1080 * 3:])) > 16, 'logo is blank'
                link = test('readl 0xfdb00968')
                packets = test('readl 0xfdb00aa8')
                assert bool(link & 0x10) != args.hdmi_sink, (link, packets)
                print(f'PASS: {"HDMI" if args.hdmi_sink else "DVI"} sink: '
                      f'link={link:#x} packet_enable={packets:#x}', flush=True)
                for address, mask in ((0xfdb00044, 1 << 6),
                                      (0xfdb802c0, 4), (0xfdbe0304, 1)):
                    value = test(f'readl {address:#x}')
                    changed = value | mask if address == 0xfdb00044 else value & ~mask
                    test(f'writel {address:#x} {changed:#x}')
                    assert screenshot() != original, f'link did not blank at {address:#x}'
                    test(f'writel {address:#x} {value:#x}')
                    assert screenshot() == original, f'link did not restore at {address:#x}'
                    print(f'PASS: {address:#x} disables and restores boot logo', flush=True)
        finally:
            proc.terminate()
            proc.wait(timeout=10)
    print('PASS: bootloader logo requires the modeled HDMI link')


if __name__ == '__main__':
    main()
