#!/usr/bin/env python3
"""Exercise the opt-in RK3539 USB/IP gadget bridge end to end in QEMU.

Boots the standard qemu-rig guest image with -M rk3539,usbip-server=on
(no synthetic xHCI host) and drives the exported gadget with a minimal
USB/IP client over loopback: DEVLIST, IMPORT, control enumeration,
the rig's vendor-state control request, and a bulk memory read verified
byte-for-byte against QMP ground truth.

This tests the bridge against QEMU's USB core; it says nothing about a
physical host's USB/IP stack or real hardware.
"""
import argparse
import importlib.util
import json
import socket
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
QEMU = ROOT / 'build/qemu/qemu-system-aarch64'
RIG_IMAGE = ROOT / 'futo-bootloader/build/rk3539-tv-stick/qemu-rig/image.bin'
LOADER = ROOT / 'build/rk3539/usb-read/rk3539-standalone-loader.bin'
PACK_RIG = ROOT / 'futo-bootloader/rk/tools/pack-rk3539-direct-rk.py'
PACK_CHECK = ROOT / 'futo-bootloader/rk/tools/pack-rk3539-standalone.py'

VERSION = 0x0111
OP_REQ_DEVLIST = 0x8005
OP_REP_DEVLIST = 0x0005
OP_REQ_IMPORT = 0x8003
OP_REP_IMPORT = 0x0003
CMD_SUBMIT = 1
RET_SUBMIT = 3
CMD_UNLINK = 4
RET_UNLINK = 4
HDR = 48


class UsbipError(RuntimeError):
    pass
class Client:
    def __init__(self, host, port, timeout=10):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        self.seq = 0

    def recvn(self, n):
        buf = b''
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise UsbipError('connection closed while reading')
            buf += chunk
        return buf

    def devlist(self):
        self.sock.sendall(struct.pack('!HHI', VERSION, OP_REQ_DEVLIST, 0))
        ver, code, status = struct.unpack('!HHI', self.recvn(8))
        if (ver, code, status) != (VERSION, OP_REP_DEVLIST, 0):
            raise UsbipError(f'devlist failed {ver:#x} {code:#x} {status}')
        count = struct.unpack('!I', self.recvn(4))[0]
        devices = []
        for _ in range(count):
            desc = self.recvn(312)
            busnum, devnum, speed = struct.unpack_from('!III', desc, 288)
            vid, pid = struct.unpack_from('!HH', desc, 300)
            busid = desc[256:288].split(b'\0', 1)[0].decode()
            nintf = struct.unpack('!I', self.recvn(4))[0]
            for _ in range(nintf):
                self.recvn(4)   # interface record
            devices.append((busid, vid, pid, speed))
        return devices

    def import_device(self, busid='1-1'):
        name = busid.encode('ascii')
        self.sock.sendall(struct.pack('!HHI32s', VERSION, OP_REQ_IMPORT, 0, name))
        ver, code, status = struct.unpack('!HHI', self.recvn(8))
        if (ver, code, status) != (VERSION, OP_REP_IMPORT, 0):
            raise UsbipError(f'import failed {ver:#x} {code:#x} {status}')
        desc = self.recvn(312)
        busnum, devnum, speed = struct.unpack_from('!III', desc, 288)
        vid, pid = struct.unpack_from('!HH', desc, 300)
        actual = desc[256:288].split(b'\0', 1)[0].decode()
        if actual != busid:
            raise UsbipError(f'imported {actual!r}, expected {busid!r}')
        return vid, pid, speed

    def submit(self, setup, direction, ep, data=b'', tlen=None):
        self.seq += 1
        seq = self.seq
        if tlen is None:
            if direction == 1 and len(setup) == 8:
                tlen = struct.unpack_from('<H', setup, 6)[0]
            else:
                tlen = len(data)
        setup8 = setup if len(setup) == 8 else b'\0' * 8
        hdr = struct.pack('!10I8s', CMD_SUBMIT, seq, 1, direction, ep,
                          0, tlen, 0, 0, 0, setup8)
        self.sock.sendall(hdr + (data if direction == 0 else b''))
        reply = self.recvn(HDR)
        cmd, rseq, devid, rdir, rep = struct.unpack_from('!5I', reply)
        status, actual = struct.unpack_from('!ii', reply, 20)
        if cmd != RET_SUBMIT or rseq != seq:
            raise UsbipError(f'bad reply cmd={cmd} seq={rseq}, expected {seq}')
        payload = self.recvn(actual) if direction == 1 and actual > 0 else b''
        return status, actual, payload

    def control_in(self, setup, tries=300, delay=0.1):
        """GET-style control IN, retrying while the gadget is not up (-ENODEV)."""
        last = None
        for _ in range(tries):
            status, actual, data = self.submit(setup, 1, 0)
            if status == 0:
                return data
            last = status
            if status != -19:    # ENODEV: pullup not enabled yet
                raise UsbipError(f'control IN failed status={status}')
            time.sleep(delay)
        raise UsbipError(f'control IN never succeeded (last status={last})')

    def control_out(self, setup, data=b''):
        status, actual, _ = self.submit(setup, 0, 0, data)
        if status != 0:
            raise UsbipError(f'control OUT failed status={status}')
        return actual


def get_descriptor(client, dtype, index, length):
    setup = struct.pack('<BBHHH', 0x80, 6, (dtype << 8) | index, 0, length)
    return client.control_in(setup)


def qmp(qmp_path, command, **args):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(str(qmp_path))
    f = sock.makefile('r')
    json.loads(f.readline())
    sock.sendall(json.dumps({'execute': 'qmp_capabilities'}).encode() + b'\n')
    json.loads(f.readline())
    msg = {'execute': command}
    if args:
        msg['arguments'] = args
    sock.sendall(json.dumps(msg).encode() + b'\n')
    while True:
        reply = json.loads(f.readline())
        if 'return' in reply or 'error' in reply:
            sock.close()
            return reply


def build_package(tmp):
    package = tmp / 'rig.bin'
    subprocess.run([sys.executable, str(PACK_RIG), str(LOADER),
                    str(RIG_IMAGE), str(package),
                    '--load-address', '0xfafe4000',
                    '--limit', '0xfafef000'], check=True,
                   stdout=subprocess.DEVNULL)
    return package


def build_disk(package, tmp):
    spec = importlib.util.spec_from_file_location('rk3539_pack', PACK_CHECK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    raw = RIG_IMAGE.read_bytes()
    header, payload = module.check_package(package.read_bytes(), raw)
    disk = tmp / 'idb.img'
    with disk.open('wb') as f:
        f.seek(64 * 512)
        f.write(header + payload)
        f.truncate(16 * 1024 * 1024)
    return disk


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=3240)
    parser.add_argument('--keep', action='store_true',
                        help='keep the temporary directory on failure')
    parser.add_argument('--emmc-probe-bundle', type=Path, help='stage a read-only U-Boot eMMC probe over USB/IP')
    parser.add_argument('--emmc-image', type=Path, help='disk image for the probe; copied before use')
    parser.add_argument('--emmc-tiny-boot', action='store_true', help='expect Tiny Core desktop from the eMMC FIT')
    parser.add_argument('--emmc-fhs-boot', action='store_true', help='expect FHS root and provisioning on QEMU UART after eMMC boot')
    parser.add_argument('--fhs-otg-kernel', action='store_true', help='also stage a diagnostic kernel FIT and require its Linux output over USB/IP')
    parser.add_argument('--fhs-screen-diagnostic', action='store_true', help='require the temporary post-switch-root screen report')
    parser.add_argument('--fhs-diagnostic-graphics', action='store_true', help='expect the diagnostic with Fiat Lux unmasked')
    parser.add_argument('--fhs-mali-qemu', action='store_true', help='require a Panthor probe and its expected failure on unmodeled QEMU Mali hardware')
    args = parser.parse_args()
    if bool(args.emmc_probe_bundle) != bool(args.emmc_image):
        parser.error('--emmc-probe-bundle and --emmc-image must be used together')
    if args.emmc_tiny_boot and not args.emmc_probe_bundle:
        parser.error('--emmc-tiny-boot requires the eMMC probe bundle and image')
    if args.emmc_fhs_boot and (not args.emmc_probe_bundle or args.emmc_tiny_boot):
        parser.error('--emmc-fhs-boot requires the bundle and image and excludes --emmc-tiny-boot')
    if args.fhs_otg_kernel and not args.emmc_fhs_boot:
        parser.error('--fhs-otg-kernel requires --emmc-fhs-boot')
    if args.fhs_screen_diagnostic and not args.fhs_otg_kernel:
        parser.error('--fhs-screen-diagnostic requires --fhs-otg-kernel')
    if args.fhs_diagnostic_graphics and not args.fhs_screen_diagnostic:
        parser.error('--fhs-diagnostic-graphics requires --fhs-screen-diagnostic')
    if args.fhs_mali_qemu and not args.fhs_screen_diagnostic:
        parser.error('--fhs-mali-qemu requires --fhs-screen-diagnostic')

    for path in (QEMU, RIG_IMAGE, LOADER, PACK_RIG, PACK_CHECK):
        if not path.exists():
            raise SystemExit(f'missing {path}')

    with tempfile.TemporaryDirectory(prefix='rk3539-usbip-') as tdir:
        tmp = Path(tdir)
        package = build_package(tmp)
        disk = build_disk(package, tmp)
        if args.emmc_image:
            rig_data = disk.read_bytes()[64 * 512:]
            disk = tmp / 'probe-emmc.img'
            subprocess.run(['cp', '--reflink=auto', '--sparse=always', str(args.emmc_image), str(disk)], check=True)
            # The test-only BootROM rig occupies reserved space on the scratch copy.
            with disk.open('r+b') as image:
                image.seek(64 * 512)
                image.write(rig_data)
        serial = tmp / 'uart.log'
        qmp_path = tmp / 'qmp.sock'
        qlog = tmp / 'qemu.log'

        qemu = subprocess.Popen(
            [str(QEMU), '-M', 'rk3539,usbip-server=on',
             *(['-m', '1G'] if args.emmc_probe_bundle else []),
             *(['-global', 'rk3539-rkce.synthetic-keylad=true'] if args.emmc_probe_bundle else []),
             *(['-global', 'rk3588-dw-hdmi-qp.hdmi-sink=on'] if args.emmc_fhs_boot else []),
             '-device', 'rk3588-otg-gadget,bus=rk3539-usbip.0,port=1',
             '-drive', f'if=none,id=emmc,format=raw,file={disk}',
             '-display', 'none', '-serial', f'file:{serial}',
             '-monitor', 'none',
             '-qmp', f'unix:{qmp_path},server=on,wait=off',
             '-d', 'guest_errors,unimp,int,in_asm' if args.emmc_probe_bundle else 'guest_errors,unimp', '-D', str(qlog)],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)

        try:
            # 1. Wait for the bridge listener, then import the device.
            client = None
            for _ in range(100):
                if qemu.poll() is not None:
                    raise UsbipError('QEMU exited during boot: ' +
                                     (qemu.stderr.read() or ''))
                try:
                    client = Client(args.host, args.port, timeout=5)
                    break
                except OSError:
                    time.sleep(0.1)
            if client is None:
                raise UsbipError('bridge never started listening')
            print('PASS: TCP accept on 127.0.0.1:%d' % args.port, flush=True)

            # 2. DEVLIST before the guest is ready (static bridge metadata).
            devices = client.devlist()
            assert devices == [('1-1', 0x2207, 0x353a, 3)], devices
            print('PASS: DEVLIST reports 1-1 2207:353a (high speed)',
                  flush=True)

            # A fresh connection per session: re-import on this socket.
            vid, pid, speed = client.import_device('1-1')
            assert (vid, pid, speed) == (0x2207, 0x353a, 3), (vid, pid, speed)
            print('PASS: IMPORT 1-1 2207:353a speed=%d' % speed, flush=True)

            # 3. Enumerate: the rig answers once its gadget pullup is up.
            desc = get_descriptor(client, 1, 0, 18)
            assert len(desc) == 18, desc.hex()
            assert desc[8:12] == bytes([0x07, 0x22, 0x3A, 0x35]), desc.hex()
            print('PASS: GET_DESCRIPTOR device 2207:353a', flush=True)

            client.control_out(struct.pack('<BBHHH', 0x00, 5, 1, 0, 0))
            print('PASS: SET_ADDRESS', flush=True)

            cfg = get_descriptor(client, 2, 0, 9)
            total = struct.unpack_from('<H', cfg, 2)[0]
            assert 9 <= total <= 256, total
            cfg = get_descriptor(client, 2, 0, total)
            assert len(cfg) == total, (len(cfg), total)
            print('PASS: GET_DESCRIPTOR configuration %d bytes' % total,
                  flush=True)

            client.control_out(struct.pack('<BBHHH', 0x00, 9, 1, 0, 0))
            print('PASS: SET_CONFIGURATION(1)', flush=True)

            # 4. Rig command/state protocol: MAGIC commands on bulk OUT,
            #    progress observed through the vendor state control request
            #    (bmRequestType 0xc0, bRequest 0x56, 6 x u32: seq, phase,
            #    received, length, result, ddr_ok).  The sequence below
            #    mirrors scripts/test-rk3539-usb-read.py's rig flow.
            MAGIC = 0x31474b52
            DATA = 0x32474b52

            def state():
                raw = client.control_in(
                    struct.pack('<BBHHH', 0xc0, 0x56, 0, 0, 24))
                return struct.unpack('<6I', raw)

            def send(pkt, timeout=15):
                before = state()[0]
                status, actual, _ = client.submit(b'', 0, 1, data=pkt)
                assert status == 0, status
                deadline = time.time() + timeout
                while True:
                    words = state()
                    if words[0] != before:
                        return words
                    if time.time() > deadline:
                        raise UsbipError(f'packet not processed: {words}')
                    time.sleep(0.02)

            def cmd(opcode, length=0):
                return struct.pack('<4I', MAGIC, opcode, length, 0)

            def data_pkt(offset, data):
                return struct.pack('<4I', DATA, offset, len(data), 0) + data

            w = send(cmd(2))
            print('  cmd2 pre-DDR      -> %s' % (w,), flush=True)
            assert w[4] == 1, w
            w = send(cmd(1, 60303))
            print('  cmd1 bad length   -> %s' % (w,), flush=True)
            assert w[4] == 1, w
            ddr = (ROOT / 'rk3538_ddr_1184MHz_v1.03.bin').read_bytes()
            assert len(ddr) == 60304, len(ddr)
            w = send(cmd(1, len(ddr)))
            print('  cmd1 open upload  -> %s' % (w,), flush=True)
            assert w[1] == 1, w
            w = send(cmd(2))
            print('  cmd2 probe state  -> %s' % (w,), flush=True)
            assert w[1:5] == (1, 0, len(ddr), 1), w
            w = send(data_pkt(1, b'x'))
            print('  data bad offset   -> %s' % (w,), flush=True)
            assert w[1:5] == (1, 0, len(ddr), 1), w
            print('PASS: rig command protocol (state via control IN)', flush=True)

            last = None
            for offset in range(0, len(ddr), 496):
                last = send(data_pkt(offset, ddr[offset:offset + 496]))
                assert last[4] == 0, last
            assert last[1:4] == (2, len(ddr), len(ddr)), last
            print('PASS: %d bulk DATA packets accepted (phase=2)' %
                  ((len(ddr) + 495) // 496), flush=True)

            # The DDR bytes must have landed in guest RAM (QMP ground truth).
            ddr_file = tmp / 'ddr-ram.bin'
            reply = qmp(qmp_path, 'pmemsave', val=0xFAFD1000,
                        size=len(ddr), filename=str(ddr_file))
            assert 'return' in reply, reply
            assert ddr_file.read_bytes() == ddr, 'DDR mismatch in guest RAM'
            print('PASS: 60304 DDR bytes verifiable in guest RAM', flush=True)

            s = send(cmd(2), timeout=120)
            assert s[5] == 1 and s[4] == 0, s
            print('PASS: rig state after DDR: ddr_ok=1, result=0, seq=%d' %
                  s[0], flush=True)

            if args.emmc_probe_bundle:
                bundle = args.emmc_probe_bundle
                status, actual, greeting = client.submit(b'', 1, 1, tlen=80)
                assert status == 0 and greeting.startswith(b'Hello world\n'), (status, greeting)
                print('PASS: drained rig greeting before retained-service handoff', flush=True)
                regions = [(0x40000, 'bl31.bin'), (0xfaff0000, 'pmu.bin'),
                           (0x200000, 'uboot.bin'), (0x700000, 'service.bin'),
                           (0x8400000, 'optee.bin'), (0x14000000, 'logo.bmp'),
                           (0x3d60010, 'params.bin')]
                if args.emmc_fhs_boot:
                    regions.append((0x1e000000, 'fhs.dtb'))
                if args.fhs_otg_kernel:
                    regions.append((0x24000000, 'kernel.itb'))
                for address, name in regions:
                    payload = (bundle / name).read_bytes()
                    w = send(struct.pack('<4I', MAGIC, 16, len(payload), address))
                    assert w[4] == 0, (name, w)
                    for offset in range(0, len(payload), 496):
                        w = send(data_pkt(offset, payload[offset:offset + 496]))
                        assert w[4] == 0, (name, offset, w)
                    assert send(cmd(17))[4] == 0, name
                    saved = tmp / (name + '.verify')
                    reply = qmp(qmp_path, 'pmemsave', val=address, size=len(payload), filename=str(saved))
                    assert 'return' in reply and saved.read_bytes() == payload, name
                    print('PASS: staged and verified ' + name, flush=True)
                time.sleep(0.1)
                jump = struct.pack('<4I5Q', MAGIC, 19, 0, 0, 0x40000, 0x3d60010, 0, 0, 0)
                status, actual, _ = client.submit(b'', 0, 1, data=jump)
                assert status == 0 and actual == len(jump), (status, actual)
                captured = bytearray()
                client.sock.settimeout(180 if args.emmc_tiny_boot or args.emmc_fhs_boot else 30)
                marker = b'Linux version 6.12.69-fhs-rk3539' if args.fhs_otg_kernel else b'Starting kernel' if args.emmc_fhs_boot else b'DESKTOP-OK' if args.emmc_tiny_boot else b'EMMC_PROBE_END'
                transient_errors = 0
                # The guest's keyboard-swap sleep is guest time; under TCG it
                # can take substantially longer than 90 seconds of wall time.
                jump_deadline = time.monotonic() + 900
                while marker not in captured and b'EMMC_TINY_FAILED' not in captured and b'EMMC_FHS_FAILED' not in captured:
                    status, actual, data = client.submit(b'', 1, 1, tlen=512)
                    if args.emmc_fhs_boot and not args.fhs_otg_kernel and status == -5 and serial.exists() and b'Starting kernel' in serial.read_bytes():
                        break  # FHS does not retain the USB console after U-Boot.
                    if (args.emmc_tiny_boot or args.emmc_fhs_boot) and status == -5 and (transient_errors < 20 or (b'CONNECT_KEYBOARD_NOW' in captured and time.monotonic() < jump_deadline)):
                        transient_errors += 1
                        time.sleep(0.1)
                        continue
                    if status != 0:
                        raise UsbipError(f'probe bulk IN status {status}; USB output: {captured.decode(errors="replace")}')
                    transient_errors = 0
                    captured.extend(data)
                print('USB/IP U-Boot output:\n' + captured.decode(errors='replace'), flush=True)
                if args.emmc_fhs_boot:
                    assert b'U-Boot ' in captured and b'EMMC_FHS_LOADED' in captured
                    assert marker in captured or (not args.fhs_otg_kernel and marker in serial.read_bytes())
                    deadline = time.monotonic() + 480
                    while time.monotonic() < deadline:
                        uart = serial.read_bytes() if serial.exists() else b''
                        if (b'os-provision.service' in uart and b'FHS First Boot Provisioning' in uart and b'EXT4-fs' in uart and b'mmcblk' in uart and
                                (not args.fhs_screen_diagnostic or b'=== FHS HDMI DIAGNOSTIC END ===' in uart) and
                                (not args.fhs_mali_qemu or b'probe with driver panthor failed' in uart)):
                            break
                        time.sleep(1)
                    print('QEMU FHS UART tail:\n' + uart[-12000:].decode(errors='replace'), flush=True)
                    assert b'os-provision.service' in uart and b'FHS First Boot Provisioning' in uart and b'EXT4-fs' in uart and b'mmcblk' in uart, 'FHS root/provisioning not observed on QEMU UART'
                    assert b'systemd.mask=bootloader-update.service' in uart
                    assert b'console=tty0' in uart, 'FHS HDMI console was lost from the kernel command line'
                    if args.fhs_screen_diagnostic:
                        if args.fhs_diagnostic_graphics:
                            assert b'systemd.mask=fiatlux-server.service' not in uart
                            assert b'--- Fiat Lux journal ---' in uart
                        else:
                            assert b'systemd.mask=fiatlux-server.service' in uart
                        assert b'USERSPACE-ALIVE:' in uart
                        assert b'=== FHS HDMI DIAGNOSTIC END ===' in uart, 'post-switch-root report missing'
                    if args.fhs_mali_qemu:
                        assert b'panthor fb000000.gpu:' in uart and b'probe with driver panthor failed' in uart, 'expected unmodeled Mali probe failure not observed'
                        print('PASS: Panthor probed; Mali initialization failed as expected on unmodeled QEMU hardware', flush=True)
                    print('PASS: FHS mounted eMMC root and started provisioning in QEMU', flush=True)
                elif args.emmc_tiny_boot:
                    assert b'U-Boot ' in captured and b'EMMC_TINY_LOADED' in captured and marker in captured
                    print('PASS: Tiny Core desktop started from eMMC FIT over USB/IP', flush=True)
                else:
                    assert b'EMMC_PROBE_BEGIN' in captured and b'U-Boot ' in captured
                    print('PASS: read-only eMMC probe reached end marker over USB/IP', flush=True)
                return

            # 5. Bulk IN: the rig streams its USB log queue, which starts
            #    with the firmware's startup greeting (a fixed constant),
            #    so this is a byte-exact firmware->host verification.
            status, actual, payload = client.submit(b'', 1, 1, tlen=80)
            assert status == 0, status
            assert payload.startswith(b'Hello world\n'), payload
            print('PASS: bulk IN delivered the rig greeting (%d bytes): %r'
                  % (actual, payload[:actual]), flush=True)

            # 6. UNLINK round trip: cancel an URB nobody will complete by
            #    unlinking it while the gadget is idle.
            client.seq += 1
            unlink_seq = client.seq
            hdr = struct.pack('!12I', CMD_UNLINK, unlink_seq, 1, 0, 1,
                              12345, 0, 0, 0, 0, 0, 0)
            client.sock.sendall(hdr)
            reply = client.recvn(HDR)
            cmd, rseq = struct.unpack_from('!2I', reply)
            assert (cmd, rseq) == (RET_UNLINK, unlink_seq), (cmd, rseq)
            print('PASS: CMD_UNLINK answered with RET_UNLINK', flush=True)
        except BaseException:
            if serial.exists():
                print('DEBUG guest UART tail:\n' + serial.read_text(errors='replace')[-6000:], flush=True)
            if args.emmc_probe_bundle and qlog.exists():
                with qlog.open('rb') as trace:
                    trace.seek(max(0, qlog.stat().st_size - 30000))
                    print('DEBUG QEMU trace tail:\n' + trace.read().decode(errors='replace'), flush=True)
            # Best-effort ground truth while QEMU is still alive: what the
            # firmware actually received vs. what the control request said.
            for name, addr, size in (('rig-packet', 0xFAFEA1C0, 64),
                                     ('rig-state', 0xFAFEA8D8, 24),
                                     ('rig-regions', 0xFAFEA788, 136)):
                try:
                    target = tmp / (name + '.bin')
                    reply = qmp(qmp_path, 'pmemsave', val=addr, size=size,
                                filename=str(target))
                    if 'return' in reply:
                        print('DEBUG %s: %s' %
                              (name, target.read_bytes().hex()), flush=True)
                except OSError as exc:
                    print('DEBUG dump %s failed: %s' % (name, exc),
                          flush=True)
            try:
                qmp(qmp_path, 'quit')
                qemu.wait(timeout=10)
            except Exception:
                pass
            err = qemu.stderr.read() if qemu.stderr else ''
            print('DEBUG qemu stderr:\n%s' % err, flush=True)
            raise
        finally:
            if qemu.poll() is None:
                try:
                    qmp(qmp_path, 'quit')
                except OSError:
                    pass
                try:
                    qemu.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    qemu.kill()
                    qemu.wait()
            if qemu.returncode not in (0, None) and not args.keep:
                err = qemu.stderr.read() if qemu.stderr else ''
                print('QEMU rc=%d\n%s' % (qemu.returncode, err),
                      file=sys.stderr)

        print('PASS: USB/IP bridge session completed', flush=True)


if __name__ == '__main__':
    try:
        main()
    except (UsbipError, AssertionError, OSError) as exc:
        print('FAIL: %s' % exc, file=sys.stderr, flush=True)
        sys.exit(1)
