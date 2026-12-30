#!/usr/bin/env python3
"""Exercise the host socket, HDMI CEC MMIO, and GIC line on both boards."""

import argparse
import json
from pathlib import Path
import socket
import subprocess
import tempfile
import time


BOARDS = {
    'rk3539': (0xfdb00000, 'arm_gic', 163),
    'rk3588': (0xfde80000, 'arm-gicv3', 170),
}
EOM = 1 << 11


def connect(path, proc):
    deadline = time.monotonic() + 10
    sock = socket.socket(socket.AF_UNIX)
    try:
        sock.settimeout(2)
        while True:
            try:
                sock.connect(str(path))
                return sock
            except (FileNotFoundError, ConnectionRefusedError):
                if proc.poll() is not None or time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
    except BaseException:
        sock.close()
        raise


def check(qemu, machine, native=False, keyboard=False):
    hdmi, gic_type, spi = BOARDS[machine]
    vgpu = native and machine == 'rk3588'
    options = machine
    if vgpu:
        options += ',vgpu=on'
        if not keyboard:
            options += ',usb-keyboard=off'
    with tempfile.TemporaryDirectory(prefix='test-rk-cec-') as tmp:
        qtpath, cecpath, qmppath = (Path(tmp) / name for name in ('qtest', 'cec', 'qmp'))
        cmd = [qemu, '-M', options,
               '-S', '-display', 'none', '-serial', 'none',
               '-monitor', 'none', '-qmp', f'unix:{qmppath},server=on,wait=off',
               '-qtest', f'unix:{qtpath},server=on,wait=off',
               '-qtest-log', '/dev/null']
        if native:
            cmd += ['-device', 'cec-remote']
            if keyboard and not vgpu:
                cmd += ['-device', 'usb-kbd']
            if vgpu:
                cmd += ['-device', 'virtio-gpu-device,id=vgpu']
        else:
            cmd += ['-chardev', f'socket,id=cec,path={cecpath},server=on,wait=off',
                    '-global', 'rk3588-dw-hdmi-qp.cec-remote=cec']
        proc = subprocess.Popen(cmd)
        try:
            with (connect(qtpath, proc) as qt, qt.makefile('rb') as responses,
                  connect(qmppath, proc) as monitor,
                  monitor.makefile('rb') as qmp_responses):
                irqs = {}

                def qmp(name, **args):
                    msg = {'execute': name, 'arguments': args}
                    monitor.sendall(json.dumps(msg).encode() + b'\n')
                    while True:
                        reply = json.loads(qmp_responses.readline())
                        if 'event' not in reply:
                            assert 'return' in reply, (name, reply)
                            return reply['return']

                def qtest(command):
                    qt.sendall(command.encode() + b'\n')
                    reply = responses.readline().split()
                    while reply and reply[0] == b'IRQ':
                        irqs[int(reply[2])] = reply[1] == b'raise'
                        reply = responses.readline().split()
                    assert reply and reply[0] == b'OK', (command, reply)
                    return int(reply[1], 0) if len(reply) > 1 else None

                def read(offset):
                    return qtest(f'readl {hdmi + offset:#x}')

                def write(offset, value):
                    qtest(f'writel {hdmi + offset:#x} {value:#x}')

                def tap(command):
                    remote.sendall(command)
                    return remote.recv(1)

                def key(name, *states):
                    target = {'device': 'vgpu'} if vgpu else {}
                    qmp('input-send-event', **target, events=[
                        {'type': 'key', 'data': {'down': down, 'key': {
                            'type': 'qcode', 'data': name}}} for down in states])

                def irq():
                    read(0x4000)  # Drain any asynchronous IRQ notifications.
                    return irqs.get(spi, False)

                def edid(offset):
                    data = bytearray()
                    for pos in range(offset, offset + 128, 16):
                        write(0xf4, (15 << 20) | (pos << 12) | (0x50 << 5) | 4)
                        assert read(0x3020) == 1
                        write(0x3028, 1)
                        for reg in range(0x10c, 0x11c, 4):
                            data.extend(read(reg).to_bytes(4, 'little'))
                    assert not sum(data) % 256
                    return data

                assert 'QMP' in json.loads(qmp_responses.readline())
                qmp('qmp_capabilities')
                path = '/machine/unattached'
                devices = qmp('qom-list', path=path)
                gic = next(d['name'] for d in devices if d['type'] == f'child<{gic_type}>')
                qtest(f'irq_intercept_in {path}/{gic}')

                assert edid(0)[126] == 1
                assert edid(128)[6:12] == bytes.fromhex('65 03 0c 00 10 00')
                if native:
                    qmp('cont')
                    check_keys(read, write, irq, key, keyboard)
                    print(f'PASS: {machine} {"virtio-gpu " if vgpu else ""}'
                          f'CEC host input {"with" if keyboard else "without"} USB keyboard')
                    return

                with connect(cecpath, proc) as remote:
                    check_socket(read, write, irq, tap)
        finally:
            proc.terminate()
            proc.wait(timeout=10)
    print(f'PASS: {machine} CEC EDID, addresses, six tap pairs, and IRQ delivery')


def check_socket(read, write, irq, tap):
    assert tap(b'?') == tap(b'u') == b'W'
    assert tap(b'x') == b'E'

    # TV address is occupied, playback address 4 is available.
    write(0x1024, 0x00)
    write(0x1000, 1)
    assert read(0x4000) == 1
    write(0x4008, 1)
    write(0x1024, 0x44)
    write(0x1000, 1)
    assert read(0x4000) == 2
    write(0x4008, 2)
    write(0x100c, (1 << 4) | (1 << 15))
    assert tap(b'?') == b'R'

    for index, (button, code) in enumerate(zip(b'oudlrb', (0, 1, 2, 3, 4, 13))):
        write(0x4004, 0)
        assert tap(bytes([button])) == b'K'
        assert tap(b'?') == tap(b'u') == b'B'
        assert read(0x4000) == EOM and not irq()
        write(0x4004, EOM)
        check_pair(read, write, irq, code, unlock_first=bool(index % 2))
        assert tap(b'?') == b'R'

    write(0x100c, 0)
    assert tap(b'u') == b'W'


def check_pair(read, write, irq, code, unlock_first=False):
    assert irq()
    assert read(0x1040) == 2 and read(0x1054) == 1
    assert read(0x1044) == (code << 16) | 0x4404
    # Both acknowledgement orders must preserve the press.
    if unlock_first:
        write(0x1054, 1)
        assert read(0x1044) == (code << 16) | 0x4404
        write(0x4008, EOM)
    else:
        write(0x4008, EOM)
        assert not irq()
        assert read(0x1044) == (code << 16) | 0x4404
        write(0x1054, 1)
    assert irq() and read(0x4000) == EOM
    assert read(0x1040) == 1 and read(0x1044) == 0x4504
    write(0x4008, EOM)
    write(0x1054, 1)
    assert not irq() and read(0x4000) == 0


def check_keys(read, write, irq, key, keyboard):
    key('up', True, False)
    assert read(0x4000) == 0 and not irq()  # no claimed address
    write(0x100c, (1 << 4) | (1 << 15))
    write(0x4004, EOM)
    key('a', True, False)
    assert read(0x4000) == 0 and not irq()
    for name, code in zip(('ret', 'up', 'down', 'left', 'right', 'backspace'),
                          (0, 1, 2, 3, 4, 13)):
        key(name, True)
        for opcode, expected in [(0x44, code), (0x45, 0)]:
            if keyboard:
                assert read(0x4000) == 0 and not irq()
            else:
                check_frame(read, write, irq, opcode, expected)
            if opcode == 0x44:
                key(name, True)  # host autorepeat must not send an immediate frame
                assert not irq()
                key(name, False)
        assert read(0x4000) == 0 and not irq()

    if not keyboard:
        key('down', True)
        check_frame(read, write, irq, 0x44, 2)
        for _ in range(3):
            end = time.monotonic() + 1
            while not irq() and time.monotonic() < end:
                time.sleep(.005)
            check_frame(read, write, irq, 0x44, 2)
        key('down', False)
        check_frame(read, write, irq, 0x45, 0)
        time.sleep(.15)
        assert not irq()

        # A quick release must wait for the guest to consume the press.
        key('ret', True, False)
        check_pair(read, write, irq, 0)

        # OK and Back remain single-action even when held past the repeat interval.
        for name, code in [('ret', 0), ('backspace', 13)]:
            key(name, True)
            check_frame(read, write, irq, 0x44, code)
            time.sleep(.15)
            assert not irq()
            key(name, False)
            check_frame(read, write, irq, 0x45, 0)


def check_frame(read, write, irq, opcode, code):
    assert irq() and read(0x4000) == EOM
    assert read(0x1040) == (2 if opcode == 0x44 else 1)
    assert read(0x1044) == (code << 16) | (opcode << 8) | 4
    write(0x4008, EOM)
    write(0x1054, 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qemu', default='build/qemu/qemu-system-aarch64')
    parser.add_argument('--machine', choices=BOARDS, action='append')
    args = parser.parse_args()
    for machine in args.machine or BOARDS:
        check(args.qemu, machine)
        check(args.qemu, machine, native=True)
        check(args.qemu, machine, native=True, keyboard=True)


if __name__ == '__main__':
    main()
