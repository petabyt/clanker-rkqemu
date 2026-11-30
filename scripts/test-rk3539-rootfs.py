#!/usr/bin/env python3
"""Verify autonomous boot and ext4 persistence across two cold QEMU starts."""
import argparse
import os
from pathlib import Path
import re
import selectors
import shutil
import subprocess
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parent.parent
MODEL = b'Machine model: Rockchip RK3539 EVB1 DDR4 V10 Board'
PROMPT = b'rk3539# '
ROOT_CHECK = (
    b"dev=$(busybox awk '$5 == \"/\" && $6 ~ /^rw(,|$)/ && "
    b"$(NF-2) == \"ext4\" { print $3 }' /proc/self/mountinfo); "
    b'disk=$(busybox readlink -f /sys/dev/block/"$dev"); '
    b'case "$disk" in */fde10000.mmc/*/mmcblk*p3) true;; *) false;; esac && '
    b'busybox grep -qx PARTNAME=rootfs "$disk/uevent"'
)
HDMI_CHECK = (
    b'set -- /sys/class/drm/card*-HDMI-A-*; '
    b'test "$#" = 1 && echo detect > "$1/status" && '
    b'busybox grep -qx connected "$1/status" && '
    b'busybox grep -qx 1920x1080 "$1/modes" && '
    b'echo HDMI_EDID_BEGIN && busybox od -An -v -tx1 "$1/edid" && '
    b"echo HDMI_EDID_'END'"
)


def boot(qemu, image, command, reply, extra_args=(), on_output=None):
    cmd = [qemu, '-M', 'rk3539', '-nographic', '-monitor', 'none',
           '-drive', f'if=none,id=emmc,format=raw,file={image}', *extra_args]
    output = bytearray()
    expected = re.compile(rb'\n' + reply + rb'\r?\n')
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT) as proc, selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        deadline = time.monotonic() + 60
        sent = False
        try:
            while (remaining := deadline - time.monotonic()) > 0:
                if not selector.select(remaining):
                    break
                chunk = os.read(proc.stdout.fileno(), 4096)
                if not chunk:
                    break
                output.extend(chunk)
                if b'Kernel panic' in output or b'Internal error:' in output:
                    break
                if not sent and MODEL in output and PROMPT in output:
                    proc.stdin.write(b'\x1b[1;1R' + command + b'\n')
                    proc.stdin.flush()
                    sent = True
                if sent and on_output:
                    on_output(output, proc.stdin)
                if sent and expected.search(output):
                    return bytes(output)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    raise SystemExit(f'FAIL: no {reply.decode()} from autonomous EVB boot:\n'
                     f'{output.decode(errors="replace")}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qemu', default=ROOT / 'build/qemu/qemu-system-aarch64')
    parser.add_argument('--image', type=Path, default=ROOT / 'build/rk3539/emmc-rootfs.img')
    parser.add_argument('--hdmi-detect', action='store_true',
                        help='verify native HDMI detection and EDID instead of persistence')
    args = parser.parse_args()
    token = uuid.uuid4().hex.encode()
    with tempfile.TemporaryDirectory(prefix='rk3539-rootfs-') as temp:
        disk = Path(temp) / 'emmc.img'
        shutil.copyfile(args.image, disk)
        if args.hdmi_detect:
            output = boot(args.qemu, disk, HDMI_CHECK, b'HDMI_EDID_END')
            match = re.search(rb'\nHDMI_EDID_BEGIN\r?\n([\da-f \r\n]+)\nHDMI_EDID_END', output)
            edid = bytes.fromhex(match[1].decode()) if match else b''
            if (len(edid) != 128 or edid[:8] != b'\x00\xff\xff\xff\xff\xff\xff\x00' or
                    sum(edid) % 256 or b'Pre-PLL unlock' in output):
                raise SystemExit('FAIL: invalid native HDMI EDID or PHY pre-PLL did not lock\n'
                                 + output[-4000:].decode(errors='replace'))
            print('PASS: RK3539 native HDMI connected, valid EDID, 1920x1080 advertised')
            return
        boot(args.qemu, disk, ROOT_CHECK +
             b' && test ! -e /root/persistence && echo ' + token +
             b' > /root/persistence && busybox sync && echo RK3539_ROOTFS_WRITTEN',
             b'RK3539_ROOTFS_WRITTEN')
        print('RK3539_ROOTFS_WRITTEN', flush=True)
        boot(args.qemu, disk, ROOT_CHECK + b' && test "$(busybox cat /root/persistence)" = ' +
             token + b' && echo RK3539_ROOTFS_PERSISTED', b'RK3539_ROOTFS_PERSISTED')
        print('RK3539_ROOTFS_PERSISTED')
    print('PASS: RK3539 autobooted from writable eMMC ext4 and retained data across cold boots')


if __name__ == '__main__':
    main()
