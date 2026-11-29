#!/usr/bin/env python3
"""Run the unmodified RK3588 ROM's DWC3 routines against a QEMU xHCI host.

This invokes the ROM's USB init and poll functions, not its full boot path.
"""
import json
import binascii
import importlib.util
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import time

qemu = sys.argv[1] if len(sys.argv) > 1 else "build/qemu/qemu-system-aarch64"
firmware = sys.argv[2] if len(sys.argv) > 2 else "build/dwc3-maskrom-harness.bin"
stage2 = sys.argv[3] if len(sys.argv) > 3 else None
bench = sys.argv[4] if len(sys.argv) > 4 else None
boot = bench if bench and bench.startswith("boot-") else None
ep0_resident = boot == "boot-ep0-tinycore-resident"
ep0_rk = boot == "boot-ep0-tinycore-rk"
ep0_linux = boot == "boot-ep0-tinycore" or ep0_resident or ep0_rk
if boot:
    bench = None
tmp = tempfile.TemporaryDirectory(prefix="dwc3-guest-", dir="/tmp/opencode")
sock_path = tmp.name + "/qmp"
trace = Path(tmp.name) / "reset.trace"
trace_args = ["-trace", "enable=memory_region_ops_write", "-D", str(trace)] if bench else []
serial = Path(tmp.name) / "serial"
linux_args = []
if boot == "boot-linux":
    linux = Path("linux/linux-7.2.9")
    kernel = linux / "arch/arm64/boot/Image"
    dtb = Path(tmp.name) / "linux.dtb"
    dtb.write_bytes(Path("images/rk3588-qemu.dtb").read_bytes())
    spec = Path(tmp.name) / "init.list"
    spec.write_text("dir /dev 0755 0 0\nnod /dev/console 0600 0 0 c 5 1\n"
                    f"nod /dev/mem 0600 0 0 c 1 1\nfile /init {sys.argv[6]} 0755 0 0\n")
    initrd = Path(tmp.name) / "init.cpio"
    initrd.write_bytes(subprocess.check_output([linux / "usr/gen_init_cpio", spec]))

    def fdt(*args):
        subprocess.run(["fdtput", *map(str, args)], check=True)

    fdt("-t", "x", dtb, "/chosen", "linux,initrd-start", 0, "8000000")
    fdt("-t", "x", dtb, "/chosen", "linux,initrd-end", 0, f"{0x8000000 + initrd.stat().st_size:x}")
    fdt("-t", "s", dtb, "/chosen", "bootargs", "earlycon console=ttyS0,1500000 nokaslr maxcpus=1")
    fdt("-t", "x", dtb, "/memory@0", "reg", 0, 0, 0, "40000000")
    fdt("-r", dtb, "/psci")
    fdt("-d", dtb, "/cpus/cpu@0", "enable-method")
    fdt("-t", "s", dtb, "/display-subsystem", "status", "disabled")
    # This EL3 trampoline has no resident runtime. Keep preload regions
    # disjoint from the bulk image (at zero) and each other.
    for image, addr, end in ((kernel, 0x02000000, 0x07000000),
                             (dtb, 0x07000000, 0x08000000),
                             (initrd, 0x08000000, 0x40000000)):
        assert image.stat().st_size <= end - addr, image
        linux_args += ["-device", f"loader,file={image},addr={addr:#x},force-raw=on"]

proc = subprocess.Popen(
    [qemu, "-M", "rk3588,sram-boot=on,maskrom-test=on", "-bios", firmware, "-S",
     "-device", "loader,file=private/rk3588_bootrom.bin,addr=0xffff0000,force-raw=on", "-display", "none",
     "-serial", f"file:{serial}" if boot else "none", "-monitor", "none",
     "-qtest", "stdio", "-qtest-log", "/dev/null",
     "-qmp", f"unix:{sock_path},server=on,wait=off",
     "-device", "rk3588-otg-gadget,bus=usb-a.0,port=1", *trace_args,
     *(["-m", "4G" if ep0_rk else "1G", "-smp", "1", "-action", "watchdog=reset"] if boot else []), *linux_args],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    text=True)

def qtest(command):
    proc.stdin.write(command + "\n")
    proc.stdin.flush()
    result = proc.stdout.readline().strip()
    if not result.startswith("OK"):
        raise RuntimeError(f"{command}: {result}")
    return result[2:].strip()

def write(addr, value):
    qtest(f"writel {addr:#x} {value:#x}")

def read(addr):
    return int(qtest(f"readl {addr:#x}"), 16)

def words(addr, values):
    for i, value in enumerate(values):
        write(addr + 4 * i, value)

def wait_for(test, what, timeout=10):
    deadline = time.monotonic() + timeout
    while not test():
        if proc.poll() is not None:
            raise RuntimeError(f"QEMU exited waiting for {what}: {proc.stderr.read()}")
        if time.monotonic() >= deadline:
            regs = {hex(a): hex(read(a)) for a in
                    (0xfc00c40c, 0xfc00c80c, 0xfc00c81c, 0xff0c0000,
                     0xff0c0008, 0xff00049c, 0xff0004a0, 0xff0004a4,
                     0xff000408, 0xff0004cc, 0xff0004ec, 0xff0004f0)}
            regs["events"] = [hex(read(0xff0002e0 + i * 4)) for i in range(32)]
            if stage2:
                regs["host_events"] = [[hex(read(event + i * 16 + j * 4))
                                        for j in range(4)] for i in range(32)]
                regs["payload_marker"] = hex(read(0xff0c0010))
            if boot:
                regs["serial"] = serial.read_text(errors="replace")
                regs["watchdog"] = [hex(read(a)) for a in (0xfeaf0000, 0xfeaf0004, 0xfeaf0008)]
            raise RuntimeError(f"timeout waiting for {what}: {regs}")
        time.sleep(0.001)

def event_done(base, pointer, code=1):
    if ep0_linux:
        # Consume events as they arrive so the full upload can wrap the ring.
        global event_index
        while True:
            addr = base + (event_index % 64) * 16
            trb, _, status, control = struct.unpack(
                "<4I", bytes.fromhex(qtest(f"read {addr:#x} 16")[2:]))
            if (control & 1) != (1 ^ ((event_index // 64) & 1)):
                return False
            event_index += 1
            write(0xfc401038, (base + (event_index % 64) * 16) | 8)
            if trb == pointer:
                assert status >> 24 == code, (pointer, status)
                return True
    for i in range(64):
        addr = base + i * 16
        if read(addr) == pointer and read(addr + 12) & 1:
            actual = read(addr + 8) >> 24
            if actual != code:
                raise RuntimeError(f"xHCI completion {pointer:#x}: {actual}, wanted {code}")
            return True
    return False

def setup_ready():
    return (read(0xff00049c) == 1 and read(0xff000408) & 0x10 and
            read(0xff0004cc) & 1)

try:
    event_index = 0
    sock = socket.socket(socket.AF_UNIX)
    sock.settimeout(5)
    wait_for(lambda: os.path.exists(sock_path), "QMP socket")
    sock.connect(sock_path)
    stream = sock.makefile("rwb", buffering=0)
    stream.readline()
    for command in ("qmp_capabilities", "cont"):
        stream.write((json.dumps({"execute": command}) + "\n").encode())
        while True:
            reply = json.loads(stream.readline())
            if "error" in reply:
                raise RuntimeError(reply)
            if "return" in reply:
                break

    op, rt, db = 0xfc400020, 0xfc401000, 0xfc402000
    cmd, event, erst, dcbaa = 0x1026000, 0x1024000, 0x1025000, 0x1027000
    inp, output, ep_ring = 0x1028000, 0x1029000, 0x102a000
    host_buf, bulk_ring, bulk_buf = 0x1032000, 0x102b000, 0x1035000
    if ep0_linux:
        # The ROM writes the bundle at zero. Host DMA must not overlap it.
        cmd, event, erst, dcbaa, inp, output, ep_ring, host_buf = (
            0x10000000 + n * 4096 for n in range(8))
    wait_for(lambda: read(op + 0x400) & 1, "gadget pull-up")
    wait_for(lambda: read(0xff0c0000) == 0x87654321, "ROM init completion")
    assert read(0xff0c0004) == 0
    write(op, 2)
    words(erst, [event, 0, 64, 0])
    write(op + 0x30, dcbaa)
    write(op + 0x34, 0)
    write(op + 0x18, cmd | 1)
    write(op + 0x1c, 0)
    write(op + 0x38, 1)
    write(rt + 0x28, 1)
    write(rt + 0x30, erst)
    write(rt + 0x34, 0)
    write(rt + 0x38, event)
    write(rt + 0x3c, 0)
    write(op, 1)
    write(op + 0x400, 0x210)
    words(cmd, [0, 0, 0, (9 << 10) | 1])
    write(db, 0)
    wait_for(lambda: event_done(event, cmd), "enable slot")

    write(dcbaa + 8, output)
    write(inp + 4, 3)
    write(inp + 32, (1 << 27) | (3 << 20))
    write(inp + 36, 1 << 16)
    write(inp + 17 * 4, (64 << 16) | (4 << 3) | (3 << 1))
    write(inp + 18 * 4, ep_ring | 1)
    write(inp + 20 * 4, 8)
    words(cmd + 16, [inp, 0, 0, (11 << 10) | (1 << 24) | 1])
    write(db, 0)
    wait_for(lambda: event_done(event, cmd + 16), "SET_ADDRESS")
    wait_for(lambda: read(0xff000298) == 0x10500 and setup_ready(),
             "MaskROM rearm after address")

    words(ep_ring, [0x01000680, 0x00120000, 8, 0x30841,
                    host_buf, 0, 18, 0x10c01, 0, 0, 0, 0x1021])
    write(db + 4, 1)
    wait_for(lambda: event_done(event, ep_ring + 32), "GET_DESCRIPTOR")
    assert [read(host_buf + i * 4) for i in range(4)] == [
        0x02000112, 0x40000000, 0x350b2207, 0x00000100]
    print("PASS: actual MaskROM device descriptor")
    wait_for(setup_ready, "MaskROM descriptor status")

    # The ROM has its own configuration descriptor (32 bytes).
    words(ep_ring + 48, [0x02000680, 0x00200000, 8, 0x30841,
                         host_buf, 0, 32, 0x10c01, 0, 0, 0, 0x1021])
    write(db + 4, 1)
    wait_for(lambda: event_done(event, ep_ring + 80), "MaskROM configuration descriptor")
    assert read(host_buf) == 0x00200209
    config = bytes.fromhex(qtest(f"read {host_buf:#x} 32")[2:])
    assert config[18:32] == bytes.fromhex('07058102000200 07050202000200')
    wait_for(setup_ready, "MaskROM configuration status")
    words(ep_ring + 96, [0x00010900, 0, 8, 0x841, 0, 0, 0, 0x11021])
    write(db + 4, 1)
    wait_for(lambda: event_done(event, ep_ring + 112), "MaskROM SET_CONFIGURATION")
    wait_for(setup_ready, "MaskROM setup after configuration")
    print("PASS: actual MaskROM configuration and SET_CONFIGURATION")

    if stage2:
        # Translate the unmodified sender's USB/IP frames to the simulated
        # xHCI host. Nothing is injected into the device-side DMA buffers.
        class UsbipXhci:
            def __init__(self):
                self.reply = b""
                self.off = 128
                self.corrupt_crc = False
                self.ddr_done = False
                self.cycle = 1

            def wait_setup(self):
                # The model reports host completion before delivering the
                # gadget's delayed status event. Wait for EP0 to rearm.
                wait_for(lambda: (read(read(0xfc00c804) + 12) & 0x3f1) == 0x21,
                          "gadget setup after status")

            def device_descriptor(self, length):
                self.wait_setup()
                off = ep_ring + self.off
                words(off, [0x01000680, length << 16, 8, 0x30841,
                            host_buf, 0, length, 0x10c01, 0, 0, 0, 0x1021])
                write(db + 4, 1)
                wait_for(lambda: event_done(event, off + 32), "live device descriptor")
                self.off += 48
                return bytes.fromhex(qtest(f"read {host_buf:#x} {length}")[2:])

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def recv(self, count):
                data, self.reply = self.reply[:count], self.reply[count:]
                return data

            def sendall(self, message):
                if len(message) == 40:
                    assert struct.unpack_from("!HHI", message) == (0x111, 0x8003, 0)
                    descriptor = bytearray(312)
                    descriptor[256:259] = b"1-1"
                    struct.pack_into("!IIIHHH", descriptor, 288, 1, 1, 3, 0x2207, 0x350b, 0x100)
                    self.reply = struct.pack("!HHI", 0x111, 3, 0) + descriptor
                    return
                cmd_id, seq, devid, direction, ep, _, length, _, _, _, setup = struct.unpack_from("!10I8s", message)
                assert (cmd_id, devid, direction, ep, length) == (1, 0x10001, 0, 0, len(message) - 48)
                if not self.ddr_done:
                    assert setup[4:6] == b"\x71\x04"
                    if self.off != 128:
                        wait_for(setup_ready, "ROM setup between first-image blocks")
                    self.ddr_done = length != 4096
                else:
                    assert setup[4:6] == b"\x72\x04"
                    if ep0_linux:
                        wait_for(setup_ready, "stock ROM setup")
                    else:
                        self.wait_setup()
                data = message[48:]
                if self.corrupt_crc and length < 4096:
                    data = data[:-1] + bytes([data[-1] ^ 1])
                src = host_buf if ep0_linux else 0x1038000
                qtest(f"write {src:#x} {length:#x} 0x{data.hex()}")
                off = ep_ring + self.off
                trbs = [*struct.unpack("<II", setup), 8, 0x20840 | self.cycle,
                        src, 0, length, 0x0c00 | self.cycle,
                        0, 0, 0, 0x11020 | self.cycle]
                if ep0_linux and self.off == 176:
                    trbs += [ep_ring + 128, 0, 0, (6 << 10) | 2 | self.cycle]
                words(off, trbs)
                write(db + 4, 1)
                wait_for(lambda: event_done(event, off + 32), f"USB/IP submission {seq}")
                if ep0_linux and self.off == 176:
                    self.off = 128
                    self.cycle ^= 1
                else:
                    self.off += 48
                self.reply = struct.pack("!IIIIIii20x", 3, seq, devid, direction, ep, 0, length)

        import unittest.mock
        spec = importlib.util.spec_from_file_location("sender", "futo-bootloader/rk/tools/usbip-maskrom.py")
        sender = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sender)
        image_path = Path(tmp.name) / "image.bin"
        insns = [0xd2800202, 0xf2bfe182, 0x52824683, 0xb9000043, 0xd65f03c0]
        code = struct.pack("<5I", *insns)
        transport = UsbipXhci()
        if ep0_linux:
            # No DDR upload in this test: the ROM harness already has RAM.
            transport.ddr_done = True
            sender.send_blob(transport, 0x10001, 0, 0x472, Path(sys.argv[5]))
            try:
                wait_for(lambda: b"INIT-OK" in serial.read_bytes(), "Tiny Core /init", 30)
            except RuntimeError as exc:
                stream.write(b'{"execute":"human-monitor-command","arguments":{"command-line":"info registers"}}\n')
                while "return" not in (registers := json.loads(stream.readline())):
                    if "error" in registers:
                        break
                raise RuntimeError(f"{exc}\nCPU: {registers.get('return', registers)}\n"
                                   f"{serial.read_text(errors='replace')}") from None
            assert read(0xfc00c70c) & (1 << 22) and read(0xfc00c720) == 0, \
                "DWC3 was not halted with endpoints disabled at /init"
            if ep0_rk:
                output = serial.read_bytes()
                assert (output.index(b"one-shot watchdog armed") <
                        output.index(b"RK OTG TINY CORE: EL2 confirmed, PSCI 1.0 returned") <
                        output.index(b"INIT-OK"))
                assert b"PSCIv1.0" in output and b"Kernel panic" not in output, output
                print("PASS: rk's normal EL2 handoff and PSCI")
            if ep0_resident:
                output = serial.read_bytes()
                checkpoints = [b"one-shot watchdog armed", b"stopping DWC3",
                               b"DWC3 halted; relocating images",
                               b"images relocated; configuring EL2",
                               b"entering Linux at EL2", b"executing at EL2", b"INIT-OK"]
                positions = [output.index(marker) for marker in checkpoints]
                assert positions == sorted(positions), output
                assert b"PSCIv1.0" in output and b"Kernel panic" not in output, output
                assert b"unexpected EL3 exception" not in output, output
            if ep0_resident or ep0_rk:
                assert read(0xfeaf0000) & 1, "watchdog not armed at /init"
                sock.settimeout(35)
                watchdog = False
                while True:
                    message = json.loads(stream.readline())
                    if message.get("event") == "WATCHDOG":
                        assert message["data"]["action"] == "reset", message
                        watchdog = True
                    if message.get("event") == "RESET":
                        assert watchdog, message
                        break
                assert not read(0xfeaf0000) & 1, "watchdog remained enabled after reset"
                print("PASS: resident EL3 PSCI and one-shot watchdog through Tiny Core /init")
            print("PASS: complete Tiny Core bundle uploaded over stock EP0; INIT-OK")
            sys.exit(0)
        if bench or boot:
            sender.send_blob(transport, 0x10001, 0, 0x471, Path(stage2))
        else:
            image_path.write_bytes(code + bytes(4096))
            with unittest.mock.patch.object(sys, "argv", ["usbip-maskrom", "--host", "qemu",
                    "--busid", "1-1", "--ddr", stage2, "--os", str(image_path)]), \
                 unittest.mock.patch.object(socket, "create_connection", return_value=transport):
                sender.main()
            wait_for(lambda: read(0xff0c0010) == 0x1234, "rk second-image entry")
            print("PASS: unchanged MaskROM sender transferred both stages and rk executed stage two on the same xHCI session")

            transport.wait_setup()
            write(0xff0c0010, 0)
            transport.corrupt_crc = True
            seq = sender.send_blob(transport, 0x10001, 3, 0x472, image_path)
            transport.wait_setup()
            assert read(0xff0c0010) == 0, "bad CRC image executed"
            print("PASS: bad CRC acknowledged without entering the image")

            transport.corrupt_crc = False
            image_path.write_bytes(code.ljust(4096, b"\0"))
            sender.send_blob(transport, 0x10001, seq, 0x472, image_path)
            wait_for(lambda: read(0xff0c0010) == 0x1234, "4096-byte image entry")
            print("PASS: exact 4 KiB image with a separate CRC request after bad CRC")

        expected_desc = bytes.fromhex('120100020000004007220b35000100000001')
        if bench:
            expected_desc = expected_desc[:12] + b'\x01' + expected_desc[13:]
        elif boot:
            expected_desc = expected_desc[:12] + b'\x02' + expected_desc[13:]
        for length in (8, 18):
            assert transport.device_descriptor(length) == expected_desc[:length]
        print("PASS: live device descriptor on the inherited session, with the expected bcdDevice")

        if not (bench or boot):
            write(0xff0c0010, 0)
            seq = sender.send_blob(transport, 0x10001, seq, 0x472, image_path)
            wait_for(lambda: read(0xff0c0010) == 0x1234, "legacy boot after descriptor read")
            print("PASS: descriptor read preserves legacy EP0 image execution")

        # Configure xHCI endpoints from the original ROM descriptor. Neither
        # the gadget nor the host port is reset for the protocol switch.
        transport.wait_setup()
        write(inp + 4, 1 | (1 << 3) | (1 << 4))
        write(inp + 32, (4 << 27) | (3 << 20))
        for dci, ring, ep_type in ((3, bulk_ring, 6), (4, bulk_ring + 4096, 2)):
            words(inp + (dci + 1) * 32, [0, (512 << 16) | (ep_type << 3) | 6,
                                         ring | 1, 0, 512])
        words(cmd + 32, [inp, 0, 0, (12 << 10) | (1 << 24) | 1])
        write(db, 0)
        wait_for(lambda: event_done(event, cmd + 32), "configure bulk endpoints")
        rings = {3: bulk_ring, 4: bulk_ring + 4096}

        def bulk_td(dci, n, addr=bulk_buf):
            trb = rings[dci]
            rings[dci] += 16
            words(trb, [addr, 0, n, (1 << 10) | (1 << 5) | 1])
            write(db + 4, dci)
            wait_for(lambda: event_done(event, trb), f"bulk DCI {dci}")

        def reply(status):
            bulk_td(3, 8)
            assert read(bulk_buf) == int.from_bytes(b'RKB1', 'little')
            assert read(bulk_buf + 4) == status

        def begin(n, crc, flags=0):
            transport.wait_setup()
            words(host_buf, [n, (flags << 16) | ((crc & 255) << 8) | (crc >> 8)])
            off = transport.off
            words(ep_ring + off, [0x00010c40, 0x00080473, 8, 0x20841,
                                  host_buf, 0, 8, 0x0c01, 0, 0, 0, 0x11021])
            write(db + 4, 1)
            wait_for(lambda: event_done(event, ep_ring + off + 32), "bulk BEGIN")
            transport.off += 48

        if boot:
            wdt, marker = 0xfeaf0000, 0xff0c0010
            assert read(wdt) & 1 and read(wdt + 8), "watchdog not armed before BEGIN"
            if boot == "boot-linux":
                data = Path(sys.argv[5]).read_bytes()
                assert 4 <= len(data) <= 512
                data = data.ljust(65536 + 513, b'\0')  # Also exercise chunked CRC.
            else:
                # Record entry, then park the CPU in WFE without feeding WDT.
                data = code[:-4] + struct.pack("<II", 0xd503205f, 0x17ffffff)
            begin(len(data), binascii.crc_hqx(data, 0xffff))
            reply(1)
            if boot != "boot-idle":
                for offset in range(0, len(data), 65536):
                    block = data[offset:offset + 65536]
                    block = block.ljust((len(block) + 511) & ~511, b'\0')
                    qtest(f"write {bulk_buf:#x} {len(block)} 0x{block.hex()}")
                    n = min(len(block), 65536 - (bulk_buf & 65535))
                    bulk_td(4, n)
                    if n < len(block):
                        bulk_td(4, len(block) - n, bulk_buf + n)
                wait_for(lambda: read(read(0xfc00c834) + 12) & 1, "final result armed")
                assert read(marker) == 0 and read(0xfc00c704) & (1 << 31)
                reply(2)
                wait_for(lambda: read(0xfc00c70c) & (1 << 22), "DWC3 halt after DONE")
                if boot == "boot-hang":
                    wait_for(lambda: read(marker) == 0x1234, "verified bulk payload entry")

            # Require actual QMP watchdog and reset events, not just an MMIO
            # write or a stopped CPU. The reset boots the harness, not full ROM.
            sock.settimeout(25)
            expired = False
            try:
                while True:
                    event_msg = json.loads(stream.readline())
                    if event_msg.get("event") == "WATCHDOG":
                        assert event_msg["data"]["action"] == "reset"
                        expired = True
                    if event_msg.get("event") == "RESET":
                        assert expired, event_msg
                        break
            except (TimeoutError, ValueError) as exc:
                raise RuntimeError(f"missing watchdog reset ({boot})\n{serial.read_text()}") from exc
            assert not read(wdt) & 1, "watchdog remained enabled after reset"
            output = serial.read_bytes()
            required = [b"MASKROM BOOT: watchdog armed"]
            if boot != "boot-idle":
                required += [b"MASKROM BOOT: verified, DWC3 halted"]
            if boot == "boot-linux":
                required += [b"Run /init as init process", b"INIT-OK", b"WATCHDOG-SERVICED"]
            assert b"MASKROM BOOT: receiver stopped" not in output and b"Kernel panic" not in output, output
            at = 0
            for marker_text in required:
                at = output.find(marker_text, at)
                assert at >= 0, output.decode(errors="replace")
                print(marker_text.decode())
                at += len(marker_text)
            print(f"PASS: watchdog expired and reset QEMU ({boot})")
            sys.exit(0)

        if bench:
            if bench == "reject":
                begin(513, 0)
                reply(3)
            else:
                data = bytes(512)
                no_crc = bench in ("no-crc", "no-crc-short")
                begin(len(data), 0 if no_crc else binascii.crc_hqx(data, 0xffff), int(no_crc))
                reply(1)
                if bench in ("done", "no-crc", "no-crc-short"):
                    qtest(f"write {bulk_buf:#x} 512 0x{data.hex()}")
                    bulk_td(4, 8 if bench == "no-crc-short" else 512)
                    reply({"done": 2, "no-crc": 6, "no-crc-short": 4}[bench])
                elif bench == "bus-reset":
                    write(op + 0x400, 0x210)
                else:
                    assert bench == "idle"  # Leave OUT armed without any payload.

            # This machine mode does not implement a boot back to MaskROM.
            # Verify the actual MMIO writes and their order instead.
            def reset_requested():
                log = trace.read_text()
                request = log.find("addr 0xfd588080 value 0xef08a53c size 4 name 'grf-usb'")
                vector = log.find("addr 0xfd58a004 value 0xffff0000 size 4 name 'grf-boot'", request + 1)
                reset = log.find("addr 0xfd7c0c08 value 0xfdb9 size 4 name 'cru'", vector + 1)
                return 0 <= request < vector < reset

            try:
                if bench == "bus-reset":
                    # Distinguish reset handling from eventually hitting idle.
                    limit = time.monotonic() + 2
                    while not reset_requested() and time.monotonic() < limit:
                        time.sleep(0.01)
                    if not reset_requested():
                        raise RuntimeError("bench did not reset promptly after USB bus reset")
                wait_for(reset_requested, f"bench reset request ({bench})")
            except RuntimeError:
                print("Reset trace:", *[line for line in trace.read_text().splitlines()
                      if "ef08a53c" in line or "fdb9" in line or "ffff0000" in line][-20:],
                      sep="\n", file=sys.stderr)
                raise
            print(f"PASS: bench issued ordered MaskROM reset writes ({bench})")
            sys.exit(0)

        begin((16 << 20) + 1, 0)
        reply(3)
        begin(512, 0, 1)
        reply(3)
        write(0xff0c0010, 0)
        # 64 KiB and a padded tail. Include the legacy execution marker to
        # prove this mode stores and verifies data without entering it.
        bulk = code + bytes((i * 31) & 255 for i in range(65536 + 513 - len(code)))
        begin(len(bulk), binascii.crc_hqx(bulk, 0xffff))
        reply(1)
        for offset in range(0, len(bulk), 65536):
            data = bulk[offset:offset+65536]
            data = data.ljust((len(data) + 511) & ~511, b'\0')
            qtest(f"write {bulk_buf:#x} {len(data)} 0x{data.hex()}")
            # xHCI requires that a TRB not cross a 64-KiB boundary.
            n = min(len(data), 65536 - (bulk_buf & 65535))
            bulk_td(4, n)
            if n < len(data):
                bulk_td(4, len(data) - n, bulk_buf + n)
        reply(2)
        assert read(0xff0c0010) == 0 and read(0) == insns[0]
        assert bytes.fromhex(qtest("read 0x10000 513")[2:]) == bulk[65536:]
        print("PASS: bulk v1 reuses the ROM endpoints, verifies multiblock data and never executes it")

        begin(512, 0)
        reply(1)
        qtest(f"write {bulk_buf:#x} 512 0x{bytes(512).hex()}")
        bulk_td(4, 512)
        reply(5)
        begin(512, 0)
        reply(1)
        bulk_td(4, 8)
        reply(4)
        transport.wait_setup()
        sender.send_blob(transport, 0x10001, seq + 8, 0x472, image_path)
        wait_for(lambda: read(0xff0c0010) == 0x1234, "legacy entry after bulk rejections")
        print("PASS: bulk v1 rejects oversized, corrupt, and short transfers; legacy EP0 still works")
        sys.exit(0)

    # Vendor download to index 0x472 targets RAM at zero, avoiding the
    # harness at ff001000. A deliberately invalid CRC prevents execution.
    # Length 100 forces the ROM's chained 64-byte and bounce-buffer TRBs.
    src = 0x1038000
    for i in range(25):
        write(src + 4 * i, 0x11220000 + i)
    words(ep_ring + 128, [0x00000c40, 0x00640472, 8, 0x20841,
                          src, 0, 100, 0x0c01, 0, 0, 0, 0x11021])
    write(db + 4, 1)
    wait_for(lambda: event_done(event, ep_ring + 160), "MaskROM vendor download")
    assert [read(i * 4) for i in range(25)] == [0x11220000 + i for i in range(25)]
    print("PASS: actual MaskROM chained vendor download into RAM")

    # A CRC-valid download executes at zero, writes a marker and returns to
    # the ROM.  This proves the control transaction reaches its real handoff.
    wait_for(setup_ready, "MaskROM download status")
    insns = [0xd2800202, 0xf2bfe182, 0x52824683, 0xb9000043, 0xd65f03c0]
    payload = b"".join(i.to_bytes(4, "little") for i in insns)
    payload += binascii.crc_hqx(payload, 0xffff).to_bytes(2, "big")
    for i in range(0, len(payload), 4):
        write(src + i, int.from_bytes(payload[i:i + 4].ljust(4, b"\0"), "little"))
    words(ep_ring + 176, [0x00000c40, (len(payload) << 16) | 0x472, 8, 0x20841,
                          src, 0, len(payload), 0x0c01, 0, 0, 0, 0x11021])
    write(db + 4, 1)
    wait_for(lambda: event_done(event, ep_ring + 208), "CRC-valid MaskROM download")
    wait_for(lambda: read(0xff0c0010) == 0x1234, "MaskROM payload handoff")
    print("PASS: actual MaskROM validates CRC and executes downloaded code")

    for case, length in enumerate((7, 64, 129), start=1):
        wait_for(setup_ready, "MaskROM download status")
        payload = bytes((i * 13 + case * 17) & 0xff for i in range(length))
        for i in range(0, length, 4):
            write(src + i, int.from_bytes(payload[i:i + 4].ljust(4, b"\0"), "little"))
        off = 224 + (case - 1) * 48
        words(ep_ring + off, [0x00000c40, (length << 16) | 0x472, 8, 0x20841,
                              src, 0, length, 0x0c01, 0, 0, 0, 0x11021])
        write(db + 4, 1)
        wait_for(lambda: event_done(event, ep_ring + off + 32),
                 f"MaskROM {length}-byte vendor download")
        data = b"".join(read(i).to_bytes(4, "little")
                        for i in range(0, length, 4))[:length]
        assert data == payload, f"MaskROM {length}-byte download mismatch"
        print(f"PASS: actual MaskROM {length}-byte vendor download")

    # A full 4 KiB block is not the end of a Rockchip download. Follow it
    # with a short block and a CRC over both, then verify the ROM executes it.
    image = b"".join(i.to_bytes(4, "little") for i in insns)
    image += bytes((i * 7 + 3) & 0xff for i in range(4096 + 20 - len(image)))
    image += binascii.crc_hqx(image, 0xffff).to_bytes(2, "big")
    write(0xff0c0010, 0)
    for case, chunk in enumerate((image[:4096], image[4096:])):
        wait_for(setup_ready, "MaskROM multi-block status")
        for i in range(0, len(chunk), 4):
            write(src + i, int.from_bytes(chunk[i:i + 4].ljust(4, b"\0"), "little"))
        off = 368 + case * 48
        words(ep_ring + off, [0x00000c40, (len(chunk) << 16) | 0x472, 8, 0x20841,
                              src, 0, len(chunk), 0x0c01, 0, 0, 0, 0x11021])
        write(db + 4, 1)
        wait_for(lambda: event_done(event, ep_ring + off + 32),
                 "MaskROM multi-block download")
        if case == 0:
            assert read(0xff0c0010) == 0, "ROM executed before final block"
    wait_for(lambda: read(0xff0c0010) == 0x1234, "multi-block payload handoff")
    assert read(4096) == int.from_bytes(image[4096:4100], "little")
    print("PASS: actual MaskROM multi-block download, CRC and payload handoff")
finally:
    proc.terminate()
    proc.wait(timeout=10)
    if ep0_rk and len(sys.argv) > 6 and serial.exists():
        Path(sys.argv[6]).write_bytes(serial.read_bytes())
    tmp.cleanup()
