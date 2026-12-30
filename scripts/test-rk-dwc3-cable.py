#!/usr/bin/env python3
"""Test OTG attach, reset and detach through the USB/IP bridge."""
import importlib.util
from pathlib import Path
import struct
import subprocess
import sys
import json
import socket
import tempfile
import time

qemu = sys.argv[1] if len(sys.argv) > 1 else "build/qemu/qemu-system-aarch64"
machine = sys.argv[2] if len(sys.argv) > 2 else "rk3588"
if machine not in ("rk3588", "rk3539"):
    raise SystemExit("machine must be rk3588 or rk3539")
tmp = tempfile.TemporaryDirectory(prefix="rk-dwc3-", dir="/tmp/opencode")
qmp_path = tmp.name + "/qmp"
proc = subprocess.Popen(
    [qemu, "-M", f"{machine},usbip-server=on",
     "-S", "-display", "none", "-serial", "none", "-monitor", "none",
     "-qtest", "stdio", "-qtest-log", "/dev/null",
     "-qmp", f"unix:{qmp_path},server=on,wait=off",
     "-device", f"rk3588-otg-gadget,bus={machine}-usbip.0,port=1"],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    text=True)

def qtest(command):
    proc.stdin.write(command + "\n")
    proc.stdin.flush()
    response = proc.stdout.readline().strip()
    if not response.startswith("OK"):
        raise RuntimeError(f"{command}: {response}")
    return response[2:].strip()

def read(addr):
    return int(qtest(f"readl {addr:#x}"), 16)

def write(addr, value):
    qtest(f"writel {addr:#x} {value:#x}")

try:
    spec = importlib.util.spec_from_file_location(
        "usbip_test", Path(__file__).with_name("test-rk3539-usbip.py"))
    usbip = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(usbip)
    deadline = time.monotonic() + 5
    while True:
        try:
            client = usbip.Client("127.0.0.1", 3240, timeout=5)
            break
        except OSError:
            if proc.poll() is not None or time.monotonic() >= deadline:
                raise
            time.sleep(0.01)
    client.import_device()
    dctl, events = 0xfc00c704, 0xfc00c40c
    setup = struct.pack('<BBHHH', 0x80, 6, 0x100, 0, 18)
    assert client.submit(setup, 1, 0)[0] == -19
    write(0xfc00c400, 0x1000000)
    write(0xfc00c408, 32)
    write(0xfc00c708, 6)  # USB reset and connect-done events
    write(dctl, 0x80000000)
    # Submit asynchronously: the fixture has no EP0 handler, but the bridge
    # resets the newly attached gadget before attempting its first transfer.
    client.seq += 1
    client.sock.sendall(struct.pack('!10I8s', usbip.CMD_SUBMIT, client.seq,
                                    1, 1, 0, 0, 18, 0, 0, 0, setup))
    deadline = time.monotonic() + 5
    while read(events) != 8:
        if proc.poll() is not None or time.monotonic() >= deadline:
            raise RuntimeError('timeout waiting for USB reset events')
        time.sleep(0.01)
    assert read(events) == 8
    assert read(0x1000000) == 0x101
    assert read(0x1000004) == 0x201
    write(dctl, 0)
    reply = client.recvn(usbip.HDR)
    assert struct.unpack_from('!i', reply, 20)[0] == -19
    assert not read(0xfc00c70c) & (1 << 22)
    write(events, 8)
    assert read(0xfc00c70c) & (1 << 22)
    # A system reset must also detach and discard the controller's state.
    write(dctl, 0x80000000)
    sock = socket.socket(socket.AF_UNIX)
    sock.settimeout(5)
    deadline = time.monotonic() + 5
    while True:
        try:
            sock.connect(qmp_path)
            break
        except (FileNotFoundError, ConnectionRefusedError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)
    stream = sock.makefile("rwb", buffering=0)
    stream.readline()
    for command in ("qmp_capabilities", "system_reset"):
        stream.write((json.dumps({"execute": command}) + "\n").encode())
        while True:
            reply = json.loads(stream.readline())
            if "error" in reply:
                raise RuntimeError(reply)
            if "return" in reply:
                break
    assert read(0xfc00c400) == 0
    assert read(0xfc00c408) == 0
    assert client.submit(setup, 1, 0)[0] == -19
    client.sock.close()
    sock.close()
    print("PASS: USB/IP gadget attach, host reset events, detach, and system reset")
finally:
    proc.terminate()
    proc.wait(timeout=10)
    tmp.cleanup()
