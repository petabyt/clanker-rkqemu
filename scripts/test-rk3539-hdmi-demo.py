#!/usr/bin/env python3
"""Boot the standalone rk HDMI demo, check TX state and every scanout pixel."""
import argparse
import json
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qemu', default='build/qemu/qemu-system-aarch64')
    parser.add_argument('--image', default='build/rk3539/hdmi-demo/rk3539-hdmi-demo.bin')
    parser.add_argument('--load-address', default='0x10000')
    parser.add_argument('--led', action='store_true', help='wait for the framebuffer instead of UART')
    parser.add_argument('--dvi-test', action='store_true', help='expect fixed 1080p60 DVI with packets disabled')
    parser.add_argument('--solid-background', action='store_true', help='check the no-DMA VP0 background registers')
    parser.add_argument('--720p', dest='mode_720p', action='store_true', help='expect solid-background VIC 4')
    parser.add_argument('--appimage', type=Path)
    args = parser.parse_args()
    if args.mode_720p and not args.solid_background:
        parser.error('--720p requires --solid-background')
    if args.dvi_test and args.solid_background:
        parser.error('--dvi-test expects the framebuffer demo')
    args.led |= args.solid_background or args.dvi_test
    cmd = [str(args.appimage.resolve())] if args.appimage else [
        args.qemu, '-M', 'rk3539', '-m', '1G', '-monitor', 'none',
        '-device', f'loader,file={args.image},addr={args.load_address},cpu-num=0,force-raw=on',
    ]
    with tempfile.TemporaryDirectory(prefix='rk3539-hdmi-') as temp:
        path = Path(temp)
        cmd += ['-display', 'none', '-serial', f'file:{path}/serial',
                 '-qmp', f'unix:{path}/qmp,server=on,wait=off',
                 '-d', 'guest_errors,unimp', '-D', str(path / 'errors')]
        trace_order = args.solid_background and not args.appimage
        if trace_order:
            # The log trace backend shares the -D output file.
            cmd += ['-trace', 'memory_region_ops_write']
        with subprocess.Popen(cmd) as proc:
            try:
                for _ in range(160):
                    serial = (path / 'serial').read_bytes() if (path / 'serial').exists() else b''
                    if (path / 'qmp').exists() and (args.led or b'RK3539 EL2 DEMO DRAWN' in serial):
                        break
                    if proc.poll() is not None or b'HDMI FAIL' in serial:
                        raise RuntimeError(f'demo failed: {serial!r}')
                    time.sleep(.05)
                else:
                    raise RuntimeError(f'timed out: {serial!r}')

                with socket.socket(socket.AF_UNIX) as sock:
                    sock.settimeout(3)
                    sock.connect(str(path / 'qmp'))
                    with sock.makefile('rwb') as stream:
                        assert 'QMP' in json.loads(stream.readline())

                        def qmp(command, **arguments):
                            stream.write(json.dumps({'execute': command,
                                                     'arguments': arguments}).encode() + b'\n')
                            stream.flush()
                            while True:
                                reply = json.loads(stream.readline())
                                if 'event' not in reply:
                                    return reply['return']

                        def reg(addr):
                            line = qmp('human-monitor-command', **{
                                'command-line': f'xp /1wx 0x{addr:x}'})
                            return int(re.search(r':\s+(0x[\da-fA-F]+)', line)[1], 16)

                        qmp('qmp_capabilities')
                        if args.solid_background:
                            deadline = time.monotonic() + 4
                            while reg(0xfdbe0c2c) != 0x000ff000 or reg(0xfdb00044) & (1 << 6):
                                assert time.monotonic() < deadline, 'solid background not enabled'
                                time.sleep(.05)
                            assert not reg(0xfdbe1810) & 1, 'DMA enabled during background test'
                            assert reg(0x08000000) == 0, 'background test wrote framebuffer'
                        elif args.led:
                            # The model shows ESmart pixels, not the VP0 background.
                            # Check that firmware selects white with ESmart0 off,
                            # then wait for the framebuffer phase before capturing.
                            deadline = time.monotonic() + 8
                            while reg(0xfdbe0c2c) != 0x3fffffff:
                                assert time.monotonic() < deadline, 'white background not selected'
                                time.sleep(.05)
                            assert not reg(0xfdbe1810) & 1, 'DMA enabled during background test'
                            while not reg(0xfdbe1810) & 1:
                                assert time.monotonic() < deadline, 'framebuffer not re-enabled'
                                time.sleep(.05)
                            assert reg(0xfdbe0c2c) == 0, 'white background not cleared'
                        ppm = path / 'capture.ppm'
                        header = b'P6\n1920 1080\n255\n'
                        rgb = ('ffffff', 'ffff00', '00ffff', '00ff00', 'ff00ff', 'ff0000', '0000ff', '000000')
                        row = b''.join(bytes.fromhex(color) * 240 for color in rgb)
                        expected = header + row * 1080
                        for _ in range(0 if args.solid_background else 80 if args.led else 1):
                            qmp('screendump', filename=str(ppm), device='hdmi')
                            if ppm.read_bytes() == expected:
                                break
                            time.sleep(.05)
                        else:
                            if not args.solid_background:
                                raise AssertionError('HDMI screenshot mismatch')
                        assert not reg(0xfdb00044) & (1 << 6), 'TX video disabled'
                        if args.dvi_test:
                            assert reg(0xfdb00aa8) == 0, 'DVI packet scheduler not disabled'
                        else:
                            assert reg(0xfdb00aac) == 2, 'missing Clear AVMUTE command'
                            assert reg(0xfdb00aa8) & (1 << 3), 'general control packet disabled'
                        assert not reg(0xfd17006c) & 4, 'HDCP2 engine connected'
                        assert reg(0xfdb00968) & 0x111 == (0x10 if args.dvi_test or not args.led else 0), 'wrong TMDS link mode'
                        if args.led:
                            assert reg(0xfdb000e0) == 0, 'forced mode initialized DDC'
                        if args.led and not args.dvi_test:
                            assert reg(0xfdb00aa8) & (1 << 13), 'AVI packet disabled'
                            assert reg(0xfdb00be8) == (4 if args.mode_720p else 16), 'wrong AVI video mode'
                        assert reg(0xfdb802a4) & 1 and reg(0xfdb802bc) & 1, 'PHY PLLs unlocked'
                        assert reg(0xfdbe0304) & 0x3f == 0x33, 'VP0 not routed to HDMI0'
                        assert reg(0xfdbe0c00) & 0xf == 0xf, 'wrong VP0 HDMI output packing'
                        assert reg(0xfd060a00) == 0x00200000, 'VP0 pixel-domain reset not released'
                        if args.mode_720p:
                            assert reg(0xfdbe0c34) == (260 << 16) | 1540
                            assert reg(0xfdbe0c38) == (25 << 16) | 745
                            assert reg(0xfdbe0c48) == (1650 << 16) | 40
                            assert reg(0xfdbe0c50) == (750 << 16) | 5
                            assert reg(0xfdb80290) == 0x1a and reg(0xfdb80298) == 0x64
                            assert reg(0xfdb802b0) == 20 and reg(0xfdb802b4) == 1
                        else:
                            assert reg(0xfdbe0c34) == (192 << 16) | 2112, 'bad horizontal post window'
                            assert reg(0xfdbe0c38) == (41 << 16) | 1121, 'bad vertical post window'
                        if args.led:
                            # QEMU records these writes without resetting the machine.
                            assert reg(0xfd181000) == 0, 'reset before displaying the demo'
                            deadline = time.monotonic() + 13
                            while reg(0xfd000c08) != 0xfdb9:
                                assert time.monotonic() < deadline, 'timed out waiting for reset request'
                                time.sleep(.1)
                            assert reg(0xfd181000) == 0xef08a53c, 'wrong reset boot mode'
                            assert reg(0xfd070280) == 0x000c0000, 'missing PMU reset setup'
                            assert reg(0xfd310280) == 0x00030000, 'missing secure reset setup'
                            print('PASS: stick demo requested MaskROM reset after display hold')
                        qmp('quit')
                assert proc.wait(timeout=5) == 0
                errors = (path / 'errors').read_text().splitlines()
                if trace_order:
                    writes = []
                    diagnostics = []
                    for line in errors:
                        match = re.search(r"memory_region_ops_write .*addr (0x[\da-f]+) "
                                          r"value (0x[\da-f]+) size 4 name '([^']+)'", line)
                        if match:
                            addr, value, device = match.groups()
                            writes.append((device, int(addr, 16), int(value, 16)))
                        else:
                            diagnostics.append(line)
                    errors = diagnostics
                    order = [('rk3539.vop-post', 0xfdbe6c00, 0),
                             ('rk3588.vop2', 0xfdbe0000, 0x00108010),
                             ('rk3588.hdmi', 0xfdb00044, 0),
                             ('hdmi-phy', 0xfdb80000 + 0xbe * 4, 0x70),
                             ('hdmi-phy', 0xfdb80008, 0x80),
                             ('hdmi-phy', 0xfdb80008, 0x81),
                             ('rk3588.hdmi', 0xfdb00aac, 2),
                             ('rk3588.hdmi', 0xfdb00aa8, (1 << 13) | (1 << 3))]
                    start = 0
                    for write in order:
                        assert write in writes[start:], f'missing or out-of-order write: {write}'
                        start = writes.index(write, start) + 1
                if args.solid_background:
                    # The emulator traces the sharp control write but doesn't model the block.
                    errors = [line for line in errors if not re.fullmatch(
                        r'rk3539\.vop-post: unimplemented device write \(size 4, offset 0x800, value 0x0+\)', line)]
                if args.led:
                    # RK3539 GPIO is a stub. Check the ordered latch writes,
                    # then reject diagnostics from any other device.
                    gpio_data = [int(m[1], 16) for line in errors if (m := re.fullmatch(
                        r'rk3539\.gpio-bank: unimplemented device write \(size 4, offset 0x000, value 0x([0-9a-f]+)\)', line))]
                    expected_leds = [0x420, 0x20, 0x420]
                    if args.solid_background:
                        # QP monitor registers are unmodeled: one blue flash per group.
                        expected_leds += [0] + [0x400, 0] * 3
                    else:
                        # The model has no live VP0 line counter; red is expected.
                        expected_leds += [0x20]
                    assert gpio_data == expected_leds, gpio_data
                    errors = [line for line in errors if not line.startswith(
                        'rk3539.gpio-bank: unimplemented device ')]
                assert not errors, errors
                if args.solid_background:
                    print('PASS: solid VP0 background programmed with framebuffer DMA disabled')
                else:
                    print('PASS: RK3539 HDMI TMDS setup and demo, all 1920x1080 pixels verified')
            finally:
                if proc.poll() is None:
                    proc.terminate()


if __name__ == '__main__':
    main()
