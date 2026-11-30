#!/usr/bin/env python3
"""Check native RK3539 KMS modeset, page flip, and actual HDMI scanout."""
import argparse
import json
from pathlib import Path
import runpy
import shutil
import socket
import struct
import subprocess
import tempfile
import time

boot = runpy.run_path(str(Path(__file__).with_name('test-rk3539-rootfs.py')))['boot']


def inject_probe(disk, probe, tmp):
    # The image builder uses a 128-byte GPT entry and puts rootfs third.
    fs = tmp / 'root.ext4'
    with disk.open('r+b') as f:
        f.seek(2 * 512 + 2 * 128)
        entry = f.read(128)
        first, last = struct.unpack_from('<QQ', entry, 32)
        if entry[56:68] != 'rootfs'.encode('utf-16le') or not (
                34 <= first <= last < disk.stat().st_size // 512 - 33):
            raise SystemExit('Expected the RK3539 rootfs GPT partition')
        f.seek(first * 512)
        fs.write_bytes(f.read((last - first + 1) * 512))
        # Use a path without spaces in the debugfs command interpreter.
        shutil.copyfile(probe, tmp / 'kms')
        subprocess.run(['debugfs', '-w', '-R', 'write kms /kms', fs],
                       cwd=tmp, check=True, stdout=subprocess.DEVNULL)
        subprocess.run(['debugfs', '-w', '-R', 'set_inode_field /kms mode 0100755', fs],
                       cwd=tmp, check=True, stdout=subprocess.DEVNULL)
        f.seek(first * 512)
        f.write(fs.read_bytes())


def screenshot(sockpath, path):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(3)
        sock.connect(str(sockpath))
        with sock.makefile('rwb') as qmp:
            assert 'QMP' in json.loads(qmp.readline())
            for cmd in ({'execute': 'qmp_capabilities'},
                        {'execute': 'screendump', 'arguments': {
                            'filename': str(path), 'device': 'hdmi'}}):
                qmp.write(json.dumps(cmd).encode() + b'\n')
                qmp.flush()
                while True:
                    reply = json.loads(qmp.readline())
                    if 'event' not in reply:
                        if 'return' not in reply:
                            raise RuntimeError(reply)
                        break


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--qemu', default='build/qemu/qemu-system-aarch64')
    p.add_argument('--image', type=Path, default=Path('build/rk3539/emmc-rootfs.img'))
    p.add_argument('--probe', type=Path, required=True)
    args = p.parse_args()
    with tempfile.TemporaryDirectory(prefix='rk3539-vop-') as temp:
        tmp = Path(temp)
        disk = tmp / 'emmc.img'
        sock = tmp / 'qmp'
        shutil.copyfile(args.image, disk)
        inject_probe(disk, args.probe, tmp)
        stages = iter([(b'RK3539_KMS_RED', b'\xff\0\0'),
                       (b'RK3539_KMS_GREEN', b'\0\xff\0')])
        stage = next(stages)

        def capture(output, serial):
            nonlocal stage
            if b'\nRK3539_KMS_FAILED\r\n' in output:
                raise SystemExit(output[-3500:].decode(errors='replace'))
            if not stage or b'\n' + stage[0] + b'\r\n' not in output:
                return
            marker, color = stage
            ppm = tmp / 'capture.ppm'
            for _ in range(25):
                screenshot(sock, ppm)
                with ppm.open('rb') as f:
                    header = [f.readline().strip() for _ in range(3)]
                    pixels = f.read()
                if header == [b'P6', b'1920 1080', b'255'] and pixels == color * (1920 * 1080):
                    break
                time.sleep(0.05)
            else:
                raise SystemExit(f'FAIL: {marker.decode()} screenshot mismatch: '
                                 f'{header}, first pixels {pixels[:12].hex()}\n'
                                 f'{output[-3500:].decode(errors="replace")}')
            print(f'{marker.decode()}: verified 1920x1080 pixels', flush=True)
            stage = next(stages, None)
            serial.write(b'\n')
            serial.flush()

        boot(args.qemu, disk, b"/kms && echo RK3539_KMS_'DONE' || echo RK3539_KMS_'FAILED'",
             b'RK3539_KMS_DONE',
             ['-qmp', f'unix:{sock},server=on,wait=off'], capture)
        if stage:
            raise SystemExit('FAIL: incomplete HDMI captures')
    print('PASS: RK3539 native HDMI modeset, page flip, and VOP2 scanout')


if __name__ == '__main__':
    main()
