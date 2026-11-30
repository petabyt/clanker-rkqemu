#!/usr/bin/env python3
"""Test the opt-in, observed RK3588 watchdog reset route."""
import json
from pathlib import Path
import socket
import subprocess
import tempfile
import time


def check(cru, sgrf, should_pause):
    with tempfile.TemporaryDirectory(dir="/tmp/opencode") as tmp:
        path = str(Path(tmp) / "qmp")
        p = subprocess.Popen([
            "build/qemu/qemu-system-aarch64", "-M", "rk3588", "-S",
            "-display", "none", "-serial", "none", "-monitor", "none",
            "-global", "rk3588-wdt.check-routing=on", "-watchdog-action", "pause",
            "-qtest", "stdio", "-qtest-log", "/dev/null",
            "-qmp", f"unix:{path},server=on,wait=off"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True)
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(10)
        try:
            for _ in range(100):
                if p.poll() is not None:
                    raise RuntimeError(p.stderr.read())
                try:
                    s.connect(path)
                    break
                except (FileNotFoundError, ConnectionRefusedError):
                    time.sleep(0.05)
            stream = s.makefile("rwb", buffering=0)
            stream.readline()

            def qmp(cmd):
                stream.write((json.dumps({"execute": cmd}) + "\n").encode())
                while True:
                    reply = json.loads(stream.readline())
                    if "error" in reply:
                        raise RuntimeError(reply)
                    if "return" in reply:
                        return reply["return"]

            def qt(cmd):
                p.stdin.write(cmd + "\n")
                p.stdin.flush()
                reply = p.stdout.readline().strip()
                assert reply.startswith("OK"), (cmd, reply)
                return reply[2:].strip()

            qmp("qmp_capabilities")
            qt(f"writel 0xfd7c0c10 {cru:#x}")
            qt(f"writel 0xfd586008 {0x0c000000 | sgrf:#x}")
            assert int(qt("readl 0xfd7c0c10"), 16) == cru
            assert int(qt("readl 0xfd586008"), 16) & 0xc00 == sgrf
            qt("writel 0xfeaf0004 0")
            qt("writel 0xfeaf0000 1")
            qmp("cont")
            time.sleep(0.2)
            status = qmp("query-status")["status"]
            assert (status == "watchdog") == should_pause, status
        finally:
            s.close()
            p.terminate()
            p.wait(timeout=10)


for route, gate, expected in ((0, 0, False), (0x840, 0, False),
                              (0, 0xc00, False), (0x840, 0xc00, True)):
    check(route, gate, expected)
print("PASS: watchdog first-global route and BUSSGRF gates")
