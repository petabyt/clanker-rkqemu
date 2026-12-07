#!/usr/bin/env python3
"""Check v1.24 DDR handoff against rk3588's 8 and 16 GiB RAM maps.

Uses existing Orange Pi 5 U-Boot build artifacts; never modifies them or a
real disk. The RKNS loader is rebuilt with the unmodified supplied DDR blob.
"""

import argparse
import hashlib
import os
import re
import selectors
import subprocess
import tempfile
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
GIB = 1 << 30
LOW_END = 0xf0000000
HIGH_BASE = 1 << 32
EXPECTED_BLOB = "2853a0da7ab895af43d50615af73eccf0694115dd0202483ee1c93c9071a42c3"


def check_banks(output, size):
    # U-Boot: drivers/ram/rockchip/sdram_rk3588.c decodes OS_REG2..5 via
    # arch/arm/mach-rockchip/sdram.c:rockchip_sdram_size(); the same file's
    # dram_init_banksize() prefers DDR_MEM ATAGs when constructing these banks.
    if b"fwver: v1.24" not in output or b"\nout\r\n" not in output:
        return "v1.24 DDR training did not complete"
    if b"U-Boot SPL " not in output:
        return "U-Boot SPL did not run"
    regs = re.search(rb"fd58a208:\s+([0-9a-f]{8})\s+([0-9a-f]{8})\s+"
                     rb"([0-9a-f]{8})\s+([0-9a-f]{8})", output, re.I)
    if not regs:
        return "PMU1 GRF geometry registers were not captured"
    if not re.search(rb"001fe044:\s+00000030\s+54410052\s+0000000[1-9]",
                     output, re.I):
        return "DDR_MEM ATAG was not captured"
    words = [int(word, 16) for word in regs.groups()]
    expected = ([0x3af51af5, 0x30001005] if size == 8 * GIB else
                [0x3a051a05, 0x300010f5])
    if words != expected * 2:
        return f"unexpected geometry register readback: {words!r}"
    probe = re.search(rb"(?im)^0*" + f"{size + 0x1000:x}".encode() +
                      rb":\s+([0-9a-f]{8})", output)
    if not probe or int(probe.group(1), 16) != 0x13579bdf:
        return "relocated RAM did not alias the expected last RAM page"
    banks = [(int(a, 16), int(b, 16)) for a, b in re.findall(
        rb"DRAM bank\s*=\s*0x[0-9a-f]+\s*"
        rb"-> start\s*=\s*0x([0-9a-f]+)\s*"
        rb"-> size\s*=\s*0x([0-9a-f]+)", output, re.I)]
    if not banks:
        return "no U-Boot RAM banks found"
    # The TPL's interleaved map places the last 256 MiB at this remap
    # window, rather than at the end of QEMU's compatibility linear alias.
    remap_size = HIGH_BASE - LOW_END
    backed = [(0, LOW_END), (HIGH_BASE, size),
              (size + LOW_END, size + LOW_END + remap_size)]
    for start, length in banks:
        if not length or not any(start >= lo and start + length <= hi
                                 for lo, hi in backed):
            return f"bank {start:#x}+{length:#x} is not fully backed by RAM"
    if any(a + n > b for (a, n), (b, _) in zip(banks, banks[1:])):
        return "RAM banks overlap or are out of order"
    # The first 2 MiB belongs to BL31. U-Boot additionally reserves the
    # RK3588 16-GiB address gap, so allow at most 64 MiB beyond that.
    usable = sum(length for _, length in banks)
    if not size - (66 << 20) <= usable <= size - (2 << 20):
        return f"banks expose {usable / GIB:.3f} GiB, expected nearly {size / GIB:g} GiB"
    return None


def boot(qemu, image, size, timeout):
    qlog = image.parent / f"qemu-{size // GIB}.log"
    command = [str(qemu), "-M", "rk3588", "-m", str(size // GIB) + "G",
               "-display", "none", "-serial", "stdio", "-monitor", "none",
               "-snapshot", "-drive", f"if=sd,format=raw,file={image}",
               "-d", "guest_errors,unimp,invalid_mem", "-D", str(qlog)]
    proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT)
    output = bytearray()
    commands = [b"bdinfo\n", b"md.l fd58a208 4\n", b"md.l 1fe044 30\n",
                f"mw.l {size + LOW_END + 0x1000:x} 13579bdf\n".encode(),
                f"md.l {size + 0x1000:x} 1\n".encode()]
    state = 0
    mark = 0
    deadline = time.monotonic() + timeout
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while time.monotonic() < deadline:
                if not selector.select(min(1, max(0, deadline - time.monotonic()))):
                    continue
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    break
                output.extend(chunk)
                if state == 0 and b"Hit any key to stop autoboot" in output:
                    proc.stdin.write(b" ")
                    proc.stdin.flush()
                    state, mark = 1, len(output)
                elif state >= 1 and b"=> " in output[mark:]:
                    if state > len(commands):
                        error = check_banks(output, size)
                        if not error and qlog.exists() and qlog.stat().st_size:
                            error = "QEMU reported guest errors or unimplemented accesses: " + qlog.read_text(errors="replace")[:500]
                        return bytes(output), error
                    proc.stdin.write(commands[state - 1])
                    proc.stdin.flush()
                    state, mark = state + 1, len(output)
        return bytes(output), "timed out or exited before bdinfo completed"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qemu", type=Path, default=ROOT / "build/qemu/qemu-system-aarch64")
    parser.add_argument("--blob", type=Path, default=ROOT / "futo-bootloader/rk/img/rk3588_ddr_lp4_2112MHz_lp5_2400MHz_v1.24.bin")
    parser.add_argument("--uboot-dir", type=Path, default=ROOT / "experiments/u-boot-opi5")
    parser.add_argument("--timeout", type=int, default=120)
    args = parser.parse_args()
    if hashlib.sha256(args.blob.read_bytes()).hexdigest() != EXPECTED_BLOB:
        parser.error("DDR blob does not match pinned official v1.24 SHA-256")
    uboot = args.uboot_dir / "u-boot-rockchip.bin"
    spl = args.uboot_dir / "spl/u-boot-spl.bin"
    mkimage = args.uboot_dir / "tools/mkimage"
    with tempfile.TemporaryDirectory(prefix="rk3588-ddr-v124-") as tmp:
        tmp = Path(tmp)
        idb = tmp / "idb.bin"
        subprocess.run([str(mkimage), "-n", "rk3588", "-T", "rksd", "-d",
                        f"{args.blob}:{spl}", str(idb)], check=True)
        firmware = bytearray(uboot.read_bytes())
        loader = idb.read_bytes()
        if (len(loader) >= 0x7f8000 or len(firmware) < 0x7f8004 or
                firmware[:4] != b"RKNS" or
                firmware[0x7f8000:0x7f8004] != b"\xd0\x0d\xfe\xed"):
            raise RuntimeError("unexpected U-Boot image layout")
        firmware[:len(loader)] = loader
        image = tmp / "sd.img"
        with image.open("wb") as f:
            f.seek(0x8000)
            f.write(firmware)
            f.truncate(32 << 20)
        failed = False
        for size in (8 * GIB, 16 * GIB):
            output, error = boot(args.qemu, image, size, args.timeout)
            print(f"\n--- {size // GIB} GiB ---", flush=True)
            print(output.decode(errors="replace"), flush=True)
            print(f"{'FAIL: ' + error if error else 'PASS: RAM banks are backed and sized'}", flush=True)
            failed |= bool(error)
        return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
