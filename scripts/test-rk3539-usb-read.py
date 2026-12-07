#!/usr/bin/env python3
"""Test the standalone RK3539 USB BootROM dumper end to end in QEMU.

The guest runs build/rk3539/usb-read/sram.bin, delivered through the same
RKNS download-header record the vendor CODE471 recipe uses (the machine's
ROM substitute places the payload at the record address and enters it).
The qtest script drives a synthetic xHCI host, enumerates the gadget
(2207:353a) and exercises the read, test and reset operations against a
synthetic 32 KiB bootrom window.

This proves the gadget, the record handling and the host tool protocol.
It does not prove anything about the physical BootROM.
"""
import json
import argparse
import os
import re
import shutil
import hashlib
import gzip
import stat
import importlib.util
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
qemu = ROOT / "build/qemu/qemu-system-aarch64"
package = ROOT / "build/rk3539/usb-read/rk3539-standalone-loader.bin"
elf = ROOT / "build/rk3539/usb-read/sram.elf"
nm = "aarch64-linux-gnu-nm"
BOOTROM_BASE, BOOTROM_SIZE = 0xFFFF0000, 0x8000
CHUNK = 4000  # matches rk/tools/rk3539-usb-read.c


def qtest(command):
    proc.stdin.write(command + "\n")
    proc.stdin.flush()
    response = proc.stdout.readline().strip()
    if not response.startswith("OK"):
        raise RuntimeError(f"{command}: {response}")
    return response[2:].strip()


def write(addr, value):
    qtest(f"writel {addr:#x} {value:#x}")


def write_bytes(addr, data):
    if data:
        qtest(f'write {addr:#x} {len(data):#x} 0x{data.hex()}')


def read(addr):
    return int(qtest(f"readl {addr:#x}"), 16)


def read_bytes(addr, count):
    data = b""
    for i in range(0, count, 4):
        data += struct.pack("<I", read(addr + i))
    return data


def words(base, values):
    for i, value in enumerate(values):
        write(base + i * 4, value)


def wait_for(predicate, label, timeout=15):
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if proc.poll() is not None or time.monotonic() >= deadline:
            raise RuntimeError(f"timeout: {label}")
        time.sleep(0.001)


def wait_xhci_event(base, pointer, code=1):
    global event_cursor
    if event_slots == 1024:
        def find():
            global event_cursor
            while True:
                pos = base + (event_cursor % event_slots) * 16
                cycle = 1 ^ ((event_cursor // event_slots) & 1)
                if (read(pos + 12) & 1) != cycle:
                    return False
                event_pointer = read(pos)
                status_word = read(pos + 8)
                event_cursor += 1
                # Release each consumed event to the controller, including at wrap.
                write(0x200001038, base + (event_cursor % event_slots) * 16)
                if event_pointer == pointer:
                    status = status_word >> 24
                    assert code is None or status == code, (hex(pointer), status, code)
                    return status_word
        return wait_for(find, f'xHCI event {pointer:#x}')
    wait_for(lambda: any(
        read(base + i * 16) == pointer and read(base + i * 16 + 12) & 1
        for i in range(event_slots)), f"xHCI event {pointer:#x}")
    if code is not None:
        for i in range(event_slots):
            if read(base + i * 16) == pointer:
                assert read(base + i * 16 + 8) >> 24 == code, \
                    (hex(pointer), hex(read(base + i * 16 + 8)), code)
                return


def wait_ep0_rearmed():
    """The gadget rearms its EP0 setup TRB after each status stage."""
    global setup_generation
    if setup_generation_addr:
        generation = wait_for(lambda: (value if (value := read(setup_generation_addr)) != setup_generation else 0),
                              "gadget EP0 start command")
        setup_generation = generation
    else:
        wait_for(lambda: read(trbs + 12) == 0x823, "gadget EP0 rearm")


def wait_bulk_out_armed():
    global out_generation
    if out_generation_addr:
        out_generation = wait_for(lambda: (v if (v := read(out_generation_addr)) != out_generation else 0),
                                  'bulk OUT start command')
        return
    wait_for(lambda: read(trbs + 2 * 16 + 12) == 0x813, "gadget bulk OUT rearm")


def control(setup0, setup1, data_length, data_addr):
    """Submit one control transfer (two setup dwords) on the xHCI EP0 ring."""
    global ep_off
    wait_ep0_rearmed()
    trbs_words = [setup0, setup1, 8,
                  0x20841 if data_length and not setup0 & 0x80 else 0x30841]
    if data_length:
        trbs_words += [data_addr, 0, data_length, 0x10C01 if setup0 & 0x80 else 0xC01,
                       0, 0, 0, 0x1021 if setup0 & 0x80 else 0x11021]
    else:
        trbs_words += [0, 0, 0, 0x11021]
    words(ep_ring + ep_off, trbs_words)
    write(db + 4, 1)
    try:
        wait_xhci_event(event, ep_ring + ep_off + len(trbs_words) * 4 - 16)
    except RuntimeError:
        print('Control timeout setup:', hex(setup0), hex(setup1),
              'gadget EP0 TRBs:', qtest(f'read {trbs:#x} 32'),
              'DWC events:', hex(read(0xfc00c40c)), flush=True)
        raise
    ep_off += len(trbs_words) * 4


def bulk_out(request):
    global out_off, out_cycle
    wait_bulk_out_armed()
    if event_slots == 1024 and out_off == 0xff0:
        words(out_ring + out_off, [out_ring, 0, 0, (6 << 10) | 2 | out_cycle])
        out_off = 0
        out_cycle ^= 1
    words(out_ring + out_off, [out_src, 0, len(request), (1 << 10) | (1 << 5) | out_cycle])
    write_bytes(out_src, request)
    write(db + 4, 2)
    wait_xhci_event(event, out_ring + out_off)
    out_off += 16


def wait_bulk_in_armed():
    wait_for(lambda: read(trbs + 3 * 16 + 12) == 0x813,
             "gadget bulk IN armed")


def bulk_in(length):
    global in_off, in_cycle
    wait_bulk_in_armed()
    if event_slots == 1024 and in_off == 0xff0:
        words(in_ring + in_off, [in_ring, 0, 0, (6 << 10) | 2 | in_cycle])
        in_off = 0
        in_cycle ^= 1
    words(in_ring + in_off, [in_dst, 0, length, (1 << 10) | (1 << 5) | in_cycle])
    write(db + 4, 3)
    event_status = wait_xhci_event(event, in_ring + in_off, code=None)
    code = 0
    actual = 0
    if event_slots == 1024:
        code = event_status >> 24
        actual = length - (event_status & 0xffffff)
    else:
        for i in range(event_slots):
            if read(event + i * 16) == in_ring + in_off:
                status = read(event + i * 16 + 8)
                code = status >> 24
                actual = length - (status & 0xffffff)
    assert code in (1, 13), (hex(in_ring + in_off), code)
    in_off += 16
    return actual


def transaction(op, address, length):
    """One full read-protocol request/reply cycle."""
    bulk_out(struct.pack("<IIQI", 0x31445252, op, address, length))
    if op == 3:  # reset may complete without a reply
        try:
            bulk_in(16)
        except RuntimeError:
            return b"", None
    else:
        bulk_in(16 + length)
    status = read(in_dst + 4)
    n = read(in_dst + 8)
    data = read_bytes(in_dst + 16, n) if n else b""
    return data, status


def dump_bootrom(qmp_path, ground):
    """Read the whole bootrom window through the gadget, 4 KiB at a time."""
    data = b""
    address = BOOTROM_BASE
    while len(data) < BOOTROM_SIZE:
        chunk_size = min(CHUNK, BOOTROM_SIZE - len(data))
        chunk, status = transaction(1, address, chunk_size)
        assert status == 0, (hex(address), status)
        assert len(chunk) == chunk_size, (hex(address), len(chunk))
        data += chunk
        address += chunk_size
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(str(qmp_path))
    greeting = json.loads(sock.makefile("r").readline())
    assert "QMP" in greeting, greeting
    sock.sendall(json.dumps({"execute": "qmp_capabilities"}).encode() + b"\n")
    sock.makefile("r").readline()
    sock.sendall(json.dumps({"execute": "pmemsave",
                             "arguments": {"val": BOOTROM_BASE,
                                           "size": BOOTROM_SIZE,
                                           "filename": str(ground)}}).encode() + b"\n")
    while True:
        message = json.loads(sock.makefile("r").readline())
        if "return" in message or "error" in message:
            break
    assert "return" in message, message
    expected = ground.read_bytes()
    if data != expected:
        for i, (got, want) in enumerate(zip(data, expected)):
            if got != want:
                raise AssertionError(f"bootrom mismatch at {BOOTROM_BASE + i:#x}: "
                                     f"{got:#02x} != {want:#02x}")
        raise AssertionError(f"length mismatch {len(data)} != {len(expected)}")


def main():
    global proc, db, op, rt, event, cmd, dcbaa, ep_ring, ep_off
    global out_ring, in_ring, out_src, in_dst, out_off, in_off, out_cycle, in_cycle, trbs
    global setup_generation_addr, setup_generation
    global out_generation_addr, out_generation, event_slots, event_cursor

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--board', action='store_true',
                        help='test enumeration of the standard post-DDR rk board image')
    parser.add_argument('--first-stage', action='store_true',
                        help='test the SRAM-only pre-DDR rk gadget')
    parser.add_argument('--rig', action='store_true', help='QEMU-only DDR and EL2 integration rig')
    parser.add_argument('--rig-fast-bulk', action='store_true', help='test experimental common bulk upload and readback')
    parser.add_argument('--ddr-log', action='store_true', help='mirror DDR putchar to USB in the rig')
    parser.add_argument('--el2-hello', action='store_true', help='run EL2 greeting and return probe twice')
    parser.add_argument('--el2-hdmi', action='store_true', help='run native-EDID HDMI EL2 payload and verify gadget return')
    parser.add_argument('--el3-hdmi', action='store_true', help='run direct-call HDMI payload in EL3')
    parser.add_argument('--el3-hdmi-solid', action='store_true', help='use native-EDID solid-background variant')
    parser.add_argument('--el3-hdmi-sgrf', action='store_true', help='try documented boot-time SGRF writes')
    parser.add_argument('--el3-hdmi-quiet', action='store_true', help='record diagnostics in RAM without payload logging')
    parser.add_argument('--el3-hdmi-hpd', action='store_true', help='quiet HPD-only test, no EDID or PHY')
    parser.add_argument('--el3-hdmi-edid', action='store_true', help='quiet EDID-only test, no PHY')
    parser.add_argument('--el3-hdmi-phy', action='store_true', help='quiet pre-PLL-only test')
    parser.add_argument('--el3-hdmi-pre-tmds', action='store_true', help='stop after VOP setup, before TMDS')
    parser.add_argument('--el3-hdmi-clock', action='store_true', help='measure VP0 frame periods')
    parser.add_argument('--el3-hdmi-no-avmute', action='store_true', help='skip clear AVMUTE packet')
    parser.add_argument('--el3-hdmi-late-avi', action='store_true', help='enable AVI after PHY startup')
    parser.add_argument('--el3-hdmi-crc', action='store_true', help='compare VP0 CRC for green and black')
    parser.add_argument('--el3-hdmi-late-driver', action='store_true', help='enable TMDS driver after post-PLL lock')
    parser.add_argument('--el3-hdmi-stock-avi', action='store_true', help='use bootloader-style RGB AVI contents')
    parser.add_argument('--el3-hdmi-early-avi', action='store_true', help='write bootloader-style AVI before PHY startup')
    parser.add_argument('--el3-hdmi-avi-sched', action='store_true', help='clear AVI scheduler field-rate bit')
    parser.add_argument('--el3-hdmi-phy-cycle', action='store_true', help='cycle the PHY before TMDS startup')
    parser.add_argument('--el3-hdmi-dither', action='store_true', help='enable bootloader-style VP0 dithering')
    parser.add_argument('--el3-hdmi-stock-fb', action='store_true', help='test bootloader-style ESmart0 framebuffer')
    parser.add_argument('--el3-hdmi-stock-firewall', action='store_true', help='apply captured stock security setup for framebuffer test')
    parser.add_argument('--el3-hdmi-vop-first', action='store_true', help='configure VOP before TX link setup')
    parser.add_argument('--el3-hdmi-compare', action='store_true', help='verify matched display snapshot in RAM')
    parser.add_argument('--el3-hdmi-i2s-select', action='store_true', help='verify vendor HDMI I2S selection')
    parser.add_argument('--el3-hdmi-inno-port', action='store_true', help='test standalone Rockchip Inno PHY port')
    parser.add_argument('--el3-hdmi-qp-port', action='store_true', help='test source-derived QP transmitter with Inno PHY')
    parser.add_argument('--el3-hdmi-qp-hdcp', action='store_true', help='test rk QP with both HDCP register accesses')
    parser.add_argument('--el3-hdmi-vop-scale', action='store_true', help='test source-derived 640x360 VOP scaling')
    parser.add_argument('--el3-hdmi-vop-mixer', action='store_true', help='test source-derived single-plane VOP mixer')
    parser.add_argument('--rk-display-trace-output', type=Path, help='save QEMU MMIO writes for the VOP-first diagnostic')
    parser.add_argument('--el3-hdmi-fb-crc', action='store_true', help='compare framebuffer colors using VP0 CRC')
    parser.add_argument('--el3-hdmi-reg-snapshot', action='store_true', help='capture display clock and GRF readbacks')
    parser.add_argument('--el3-hdmi-phy-snapshot', action='store_true', help='capture physical PHY register readbacks')
    parser.add_argument('--sram-el2', choices=('success', 'fault'), help='test pre-DDR SRAM EL2 entry')
    parser.add_argument('--stock-regions', action='store_true', help='test bounded stock BL31 and BL33 transfers')
    parser.add_argument('--address-protocol', action='store_true', help='test bounded address-based transfers')
    parser.add_argument('--address-boot', action='store_true', help='also boot BL31 and U-Boot after address-based transfers')
    parser.add_argument('--address-registers', action='store_true', help='test generic jump register values')
    parser.add_argument('--address-tee', action='store_true', help='include OP-TEE in generic jump boot')
    parser.add_argument('--address-arm32', action='store_true', help='OTG-stage ARM32 RAM boot inputs and capture HDMI')
    parser.add_argument('--vendor-display-bundle', type=Path, help='test generic-jump vendor display and recovery bundle')
    parser.add_argument('--vendor-rk-driver', action='store_true', help='expect rk BL33 driver instead of vendor U-Boot')
    parser.add_argument('--vendor-direct-el3', action='store_true', help='jump directly to vendor U-Boot without BL31/BL32')
    parser.add_argument('--vendor-direct-console', action='store_true', help='expect buffered U-Boot console over USB')
    parser.add_argument('--vendor-direct-security', action='store_true', help='enter direct EL3 via stock security write shim')
    parser.add_argument('--vendor-rk-phy', action='store_true', help='verify original rk PHY sequence in source U-Boot')
    parser.add_argument('--vendor-rk-qp-clock', action='store_true', help='verify rk QP and display clock/reset operations')
    parser.add_argument('--vendor-rk-qp', action='store_true', help='verify rk QP with U-Boot clocks and resets')
    parser.add_argument('--vendor-rk-qp-uboot-packets', action='store_true', help='verify U-Boot vendor packet slot initialization')
    parser.add_argument('--vendor-rk-qp-flt-reset', action='store_true', help='verify FLT_CONFIG0 reset before TMDS setup')
    parser.add_argument('--vendor-rk-qp-hdcp', action='store_true', help='verify both HDCP writes in rk QP transplant')
    parser.add_argument('--vendor-omit-qp-hdcp-writes', action='store_true', help='verify stock QP omits both HDCP-related accesses')
    parser.add_argument('--vendor-full-rk-display', action='store_true', help='verify U-Boot handoff to complete rk display diagnostic')
    parser.add_argument('--vendor-full-rk-hybrid-sequence', action='store_true', help='verify hybrid-derived rk PLL, VP0 and TMDS ordering')
    parser.add_argument('--vendor-rk-vop', action='store_true', help='verify rk VOP replacing native U-Boot VOP in the working hybrid')
    parser.add_argument('--vendor-rk-vop-plane', action='store_true', help='verify rk ESmart0 under native U-Boot VOP setup and commit')
    parser.add_argument('--vendor-esmart0-control', action='store_true', help='verify native ESmart0 and expanded USB snapshot')
    parser.add_argument('--vendor-full-resolution-logo', action='store_true', help='verify native full-resolution U-Boot VOP framebuffer')
    parser.add_argument('--vendor-full-rk-vop-coherency', action='store_true', help='verify full rk mixer and green/red diagnostic')
    parser.add_argument('--vendor-display-trace-output', type=Path, help='save instrumented U-Boot display writes from QEMU RAM')
    parser.add_argument('--vendor-rk-minimal', action='store_true', help='expect the USB-only BL33 probe')
    parser.add_argument('--arm32-uboot', type=Path)
    parser.add_argument('--arm32-uboot-dtb', type=Path)
    parser.add_argument('--arm32-kernel', type=Path)
    parser.add_argument('--arm32-initramfs', type=Path)
    parser.add_argument('--arm32-dtb', type=Path)
    parser.add_argument('--arm32-log', type=Path)
    parser.add_argument('--arm32-screenshot', type=Path)
    parser.add_argument('--arm32-kms', action='store_true', help='wait for ARM32 KMS scanout result')
    parser.add_argument('--stock-boot', action='store_true', help='also launch transferred BL31 in QEMU')
    parser.add_argument('--stock-linux', action='store_true', help='send a Linux FIT via OTG and boot it from U-Boot')
    parser.add_argument('--stock-tee', action='store_true', help='include vendor BL32 in the stock chain')
    parser.add_argument('--stock-vendor', action='store_true', help='use S13 packaged firmware components')
    parser.add_argument('--stock-sram-check', action='store_true', help='compare DCF SRAM before handoff and at U-Boot')
    parser.add_argument('--stock-hook-probe', action='store_true', help='QEMU-only exact FuBoot SMC dispatch probe')
    parser.add_argument('--stock-hook-rk', action='store_true', help='also call the current rig USB log enqueue from BL31')
    parser.add_argument('--stock-hook-elf', type=Path, help='QEMU-only diagnostic extended rkbin BL31 ELF')
    parser.add_argument('--stock-bl33-probe', type=Path, help='replace BL33 with a RAM-only probe and check its completion word')
    parser.add_argument('--stock-recovery-probe', action='store_true', help='expect BL33 to enter EL3 recovery and verify EP0 reset')
    parser.add_argument('--stock-quiet-recovery', action='store_true', help='recovery probe has no USB banner')
    parser.add_argument('--stock-recovery-uart-check', action='store_true', help='require recovery UART marker in QEMU')
    parser.add_argument('--stock-retain-gadget', action='store_true', help='QEMU-only retain OTG and test EL3 gadget output')
    parser.add_argument('--stock-retain-linux', action='store_true', help='boot desktop kernel and capture its console over retained gadget')
    parser.add_argument('--stock-full-stick-dtb', action='store_true', help='QEMU diagnostic: stick DTB with resident DWC3 disabled and service page reserved')
    parser.add_argument('--stock-mute-unpack', action='store_true', help='add diagnostic /chosen flag to mute EL3 console during unpack')
    parser.add_argument('--stock-service-reserve-size', choices=('1000', '10000'), default='1000', help='hex size of service-adjacent reservation')
    parser.add_argument('--stock-auto-fit', action='store_true', help='QEMU diagnostic: use RAM-only U-Boot autoboot instead of UART commands')
    parser.add_argument('--stock-uboot-dir', type=Path, help='use an alternate RAM-FIT U-Boot build directory')
    parser.add_argument('--stock-display-bl33', type=Path, help='preliminary QEMU test: source U-Boot bundle with RAM logo and Linux FIT')
    parser.add_argument('--expect-usb-uboot', action='store_true', help='require U-Boot console output over the retained USB gadget')
    parser.add_argument('--export-ram-bundle', type=Path, help='export experimental no-storage RAM bundle during the full-stick test; directory must not exist')
    parser.add_argument('--small-kernel', type=Path, help='optional diagnostic kernel for the exported small FIT only')
    parser.add_argument('--micro-padding', type=int, default=0, help='bytes in an inert file in the diagnostic micro initramfs')
    parser.add_argument('--micro-padding-files', type=int, default=1, help='split inert padding across this many files')
    parser.add_argument('--export-smoke-only', action='store_true', help='diagnostic: stop after QEMU DESKTOP-OK, without display, keepalive or reset checks')
    parser.add_argument('--export-before-linux', action='store_true', help='stop after exporting the RAM bundle, before the QEMU Linux boot')
    parser.add_argument('--stock-no-gpu', action='store_true', help='QEMU diagnostic: disable GPU that overlaps the synthetic USB host')
    parser.add_argument('--stock-reset-test', action='store_true', help='test retained EP0 reset-to-MaskROM after Linux desktop')
    parser.add_argument('--vendor-autoboot', action='store_true', help='patch vendor default bootcmd for RAM-only automatic boot')
    parser.add_argument('--vendor-no-storage', action='store_true', help='disable storage nodes in vendor U-Boot DTB')
    parser.add_argument('--no-uart', action='store_true', help='do not attach a UART backend')
    parser.add_argument('--linux-bootstrap', action='store_true', help='QEMU-only: preload Linux inputs and trace the rk EL2 handoff')
    parser.add_argument('--usb-linux', action='store_true', help='receive Linux, initramfs and DTB over rig bulk USB')
    parser.add_argument('--linux-trace', type=Path, help='retain QEMU instruction trace at this path')
    parser.add_argument('--desktop', action='store_true', help='QEMU-only RK3539 HDMI desktop screenshot test')
    parser.add_argument('--desktop-4k', action='store_true', help='force 3840x2160 HDMI and check the screendump')
    parser.add_argument('--kernel-usb-log', action='store_true', help='kernel source-patched console over EL3 USB')
    parser.add_argument('--usb-keepalive', action='store_true', help='test blank kmsg keepalive after desktop startup')
    parser.add_argument('--desktop-kernel', type=Path, help='override desktop kernel for diagnostics')
    parser.add_argument('--desktop-dtb', type=Path, help='override desktop DTB for diagnostics')
    parser.add_argument('--package', type=Path,
                        help='use the actual CODE471 package with --first-stage')
    parser.add_argument('--jump-test', action='store_true',
                        help='test the fixed ROM jump instead of reset')
    args = parser.parse_args()
    if args.rig_fast_bulk and not args.rig:
        parser.error('--rig-fast-bulk requires --rig')
    if args.vendor_display_trace_output and not args.vendor_display_bundle:
        parser.error('--vendor-display-trace-output requires --vendor-display-bundle')
    if args.vendor_rk_minimal:
        args.vendor_rk_driver = True
    if args.vendor_rk_driver and not args.vendor_display_bundle:
        parser.error('--vendor-rk-driver requires --vendor-display-bundle')
    if args.vendor_rk_vop_plane and not (args.vendor_display_bundle and args.vendor_rk_qp and not args.vendor_rk_vop):
        parser.error('--vendor-rk-vop-plane requires the display bundle and rk QP, without --vendor-rk-vop')
    if args.vendor_esmart0_control and not (args.vendor_display_bundle and args.vendor_rk_qp and not (args.vendor_rk_vop or args.vendor_rk_vop_plane)):
        parser.error('--vendor-esmart0-control requires the display bundle and rk QP, without an rk VOP swap')
    if args.el3_hdmi_phy_snapshot:
        args.el3_hdmi_stock_firewall = True
    if args.vendor_display_bundle and not (args.address_protocol and args.address_boot and args.address_tee):
        parser.error('--vendor-display-bundle requires --address-protocol --address-boot --address-tee')
    if args.el3_hdmi_reg_snapshot:
        args.el3_hdmi_stock_firewall = True
    if args.el3_hdmi_fb_crc:
        args.el3_hdmi_stock_firewall = True
    if args.el3_hdmi_vop_mixer:
        args.el3_hdmi_vop_scale = True
    if args.el3_hdmi_vop_scale:
        args.el3_hdmi_compare = True
    if args.el3_hdmi_qp_hdcp:
        args.el3_hdmi_qp_port = True
    if args.el3_hdmi_qp_port:
        args.el3_hdmi_compare = True
    if args.el3_hdmi_inno_port:
        args.el3_hdmi_compare = True
    if args.el3_hdmi_i2s_select:
        args.el3_hdmi_compare = True
    if args.el3_hdmi_compare:
        args.el3_hdmi_vop_first = True
    if args.el3_hdmi_vop_first:
        args.el3_hdmi_stock_firewall = True
    if args.rk_display_trace_output and not args.el3_hdmi_vop_first:
        parser.error('--rk-display-trace-output requires a VOP-first variant')
    if args.el3_hdmi_stock_firewall:
        args.el3_hdmi_stock_fb = True
    if args.export_ram_bundle and not (args.stock_full_stick_dtb and args.stock_auto_fit and args.stock_retain_linux and args.stock_tee and args.stock_hook_elf):
        parser.error('--export-ram-bundle requires full-stick retained Linux, OP-TEE, autoboot and the BL31 hook')
    if args.ddr_log and not args.rig:
        parser.error('--ddr-log requires --rig')
    if args.el2_hello and not args.rig:
        parser.error('--el2-hello requires --rig')
    if args.el2_hdmi and not args.rig:
        parser.error('--el2-hdmi requires --rig')
    if args.el3_hdmi and not args.rig:
        parser.error('--el3-hdmi requires --rig')
    if args.el3_hdmi_solid and not args.el3_hdmi:
        parser.error('--el3-hdmi-solid requires --el3-hdmi')
    if args.el3_hdmi_sgrf and not args.el3_hdmi_solid:
        parser.error('--el3-hdmi-sgrf requires --el3-hdmi-solid')
    if args.el3_hdmi_quiet and (not args.el3_hdmi_solid or args.el3_hdmi_sgrf):
        parser.error('--el3-hdmi-quiet requires --el3-hdmi-solid without --el3-hdmi-sgrf')
    if args.el3_hdmi_hpd and not args.el3_hdmi_quiet:
        parser.error('--el3-hdmi-hpd requires --el3-hdmi-quiet')
    if args.el3_hdmi_edid and (not args.el3_hdmi_quiet or args.el3_hdmi_hpd):
        parser.error('--el3-hdmi-edid requires --el3-hdmi-quiet without --el3-hdmi-hpd')
    if args.el3_hdmi_phy and (not args.el3_hdmi_quiet or args.el3_hdmi_hpd or args.el3_hdmi_edid):
        parser.error('--el3-hdmi-phy requires quiet without HPD-only or EDID-only')
    if args.el3_hdmi_pre_tmds and (not args.el3_hdmi_quiet or args.el3_hdmi_hpd or args.el3_hdmi_edid or args.el3_hdmi_phy):
        parser.error('--el3-hdmi-pre-tmds requires quiet without another short test')
    if args.el3_hdmi_clock and (not args.el3_hdmi_quiet or args.el3_hdmi_hpd or args.el3_hdmi_edid or args.el3_hdmi_phy or args.el3_hdmi_pre_tmds):
        parser.error('--el3-hdmi-clock requires quiet without another short test')
    if args.el3_hdmi_no_avmute and (not args.el3_hdmi_quiet or args.el3_hdmi_hpd or args.el3_hdmi_edid or args.el3_hdmi_phy or args.el3_hdmi_pre_tmds or args.el3_hdmi_clock):
        parser.error('--el3-hdmi-no-avmute requires quiet without another test variant')
    if args.el3_hdmi_late_avi and (not args.el3_hdmi_quiet or args.el3_hdmi_hpd or args.el3_hdmi_edid or args.el3_hdmi_phy or args.el3_hdmi_pre_tmds or args.el3_hdmi_clock or args.el3_hdmi_no_avmute):
        parser.error('--el3-hdmi-late-avi requires quiet without another test variant')
    if args.el3_hdmi_crc and (not args.el3_hdmi_quiet or args.el3_hdmi_hpd or args.el3_hdmi_edid or args.el3_hdmi_phy or args.el3_hdmi_pre_tmds or args.el3_hdmi_clock or args.el3_hdmi_no_avmute or args.el3_hdmi_late_avi):
        parser.error('--el3-hdmi-crc requires quiet without another test variant')
    if args.el3_hdmi_late_driver and (not args.el3_hdmi_quiet or args.el3_hdmi_hpd or args.el3_hdmi_edid or args.el3_hdmi_phy or args.el3_hdmi_pre_tmds or args.el3_hdmi_clock or args.el3_hdmi_no_avmute or args.el3_hdmi_late_avi or args.el3_hdmi_crc):
        parser.error('--el3-hdmi-late-driver requires quiet without another test variant')
    if args.el3_hdmi_stock_avi and (not args.el3_hdmi_quiet or args.el3_hdmi_hpd or args.el3_hdmi_edid or args.el3_hdmi_phy or args.el3_hdmi_pre_tmds or args.el3_hdmi_clock or args.el3_hdmi_no_avmute or args.el3_hdmi_late_avi or args.el3_hdmi_crc or args.el3_hdmi_late_driver):
        parser.error('--el3-hdmi-stock-avi requires quiet without another test variant')
    if args.el3_hdmi_early_avi and (not args.el3_hdmi_quiet or args.el3_hdmi_hpd or args.el3_hdmi_edid or args.el3_hdmi_phy or args.el3_hdmi_pre_tmds or args.el3_hdmi_clock or args.el3_hdmi_no_avmute or args.el3_hdmi_late_avi or args.el3_hdmi_crc or args.el3_hdmi_late_driver or args.el3_hdmi_stock_avi):
        parser.error('--el3-hdmi-early-avi requires quiet without another test variant')
    if args.el3_hdmi_avi_sched and (not args.el3_hdmi_quiet or args.el3_hdmi_hpd or args.el3_hdmi_edid or args.el3_hdmi_phy or args.el3_hdmi_pre_tmds or args.el3_hdmi_clock or args.el3_hdmi_no_avmute or args.el3_hdmi_late_avi or args.el3_hdmi_crc or args.el3_hdmi_late_driver or args.el3_hdmi_stock_avi or args.el3_hdmi_early_avi):
        parser.error('--el3-hdmi-avi-sched requires quiet without another test variant')
    if args.el3_hdmi_phy_cycle and (not args.el3_hdmi_quiet or args.el3_hdmi_hpd or args.el3_hdmi_edid or args.el3_hdmi_phy or args.el3_hdmi_pre_tmds or args.el3_hdmi_clock or args.el3_hdmi_no_avmute or args.el3_hdmi_late_avi or args.el3_hdmi_crc or args.el3_hdmi_late_driver or args.el3_hdmi_stock_avi or args.el3_hdmi_early_avi or args.el3_hdmi_avi_sched):
        parser.error('--el3-hdmi-phy-cycle requires quiet without another test variant')
    if args.el3_hdmi_dither and (not args.el3_hdmi_quiet or any((args.el3_hdmi_hpd, args.el3_hdmi_edid, args.el3_hdmi_phy, args.el3_hdmi_pre_tmds, args.el3_hdmi_clock, args.el3_hdmi_no_avmute, args.el3_hdmi_late_avi, args.el3_hdmi_crc, args.el3_hdmi_late_driver, args.el3_hdmi_stock_avi, args.el3_hdmi_early_avi, args.el3_hdmi_avi_sched, args.el3_hdmi_phy_cycle))):
        parser.error('--el3-hdmi-dither requires quiet without another test variant')
    if args.el3_hdmi_stock_fb and (not args.el3_hdmi_quiet or any((args.el3_hdmi_hpd, args.el3_hdmi_edid, args.el3_hdmi_phy, args.el3_hdmi_pre_tmds, args.el3_hdmi_clock, args.el3_hdmi_no_avmute, args.el3_hdmi_late_avi, args.el3_hdmi_crc, args.el3_hdmi_late_driver, args.el3_hdmi_stock_avi, args.el3_hdmi_early_avi, args.el3_hdmi_avi_sched, args.el3_hdmi_phy_cycle, args.el3_hdmi_dither))):
        parser.error('--el3-hdmi-stock-fb requires quiet without another test variant')
    if args.sram_el2 and not args.rig:
        parser.error('--sram-el2 requires --rig')
    if args.stock_regions and not args.rig:
        parser.error('--stock-regions requires --rig')
    if args.address_protocol and (not args.rig or args.stock_regions):
        parser.error('--address-protocol requires --rig without --stock-regions')
    if args.address_boot and (not args.address_protocol or args.no_uart):
        parser.error('--address-boot requires --address-protocol and QEMU UART observation')
    if args.address_registers and (not args.address_protocol or args.address_boot):
        parser.error('--address-registers requires --address-protocol without --address-boot')
    if args.address_tee and not args.address_boot:
        parser.error('--address-tee requires --address-boot')
    if args.address_arm32 and (not args.address_boot or not args.address_tee or not all((args.arm32_uboot, args.arm32_uboot_dtb, args.arm32_kernel, args.arm32_initramfs, args.arm32_dtb, args.arm32_log, args.arm32_screenshot))):
        parser.error('--address-arm32 requires --address-boot --address-tee and all --arm32-* paths')
    if args.stock_boot and (not args.stock_regions or args.no_uart):
        parser.error('--stock-boot requires --stock-regions and a QEMU UART')
    if args.stock_linux and not args.stock_boot:
        parser.error('--stock-linux requires --stock-boot')
    if args.stock_tee and not args.stock_boot:
        parser.error('--stock-tee requires --stock-boot')
    if args.stock_vendor and not args.stock_tee:
        parser.error('--stock-vendor requires --stock-tee')
    if args.stock_sram_check and (not args.stock_boot or args.vendor_autoboot):
        parser.error('--stock-sram-check requires --stock-boot without --vendor-autoboot')
    if args.stock_hook_probe and (not args.stock_vendor or args.stock_linux or args.stock_sram_check):
        parser.error('--stock-hook-probe requires --stock-vendor without Linux or SRAM check')
    if args.stock_hook_rk and not args.stock_hook_probe:
        parser.error('--stock-hook-rk requires --stock-hook-probe')
    if args.stock_hook_elf and (not args.stock_boot or args.stock_vendor):
        parser.error('--stock-hook-elf requires stock boot with rkbin BL31')
    if args.stock_retain_gadget and not args.stock_hook_elf:
        parser.error('--stock-retain-gadget requires --stock-hook-elf')
    if args.stock_retain_linux and not (args.stock_retain_gadget and args.stock_linux and args.stock_tee):
        parser.error('--stock-retain-linux requires --stock-retain-gadget --stock-linux --stock-tee')
    if args.stock_full_stick_dtb and not args.stock_retain_linux:
        parser.error('--stock-full-stick-dtb requires --stock-retain-linux')
    if args.stock_auto_fit and (not args.stock_full_stick_dtb or args.stock_vendor):
        parser.error('--stock-auto-fit requires --stock-full-stick-dtb without --stock-vendor')
    if args.stock_display_bl33 and not (args.stock_auto_fit and args.stock_hook_elf and args.stock_tee):
        parser.error('--stock-display-bl33 requires the retained full-stick BL31/BL32 RAM FIT chain')
    if args.stock_uboot_dir and (not args.stock_auto_fit or args.stock_display_bl33):
        parser.error('--stock-uboot-dir requires --stock-auto-fit without --stock-display-bl33')
    if args.stock_no_gpu and not args.stock_full_stick_dtb:
        parser.error('--stock-no-gpu requires --stock-full-stick-dtb')
    if args.stock_reset_test and not args.stock_retain_linux:
        parser.error('--stock-reset-test requires --stock-retain-linux')
    if args.stock_hook_elf and args.stock_linux and not args.stock_retain_linux:
        parser.error('--stock-hook-elf with Linux requires --stock-retain-linux')
    if args.vendor_autoboot and not (args.stock_vendor and args.stock_linux):
        parser.error('--vendor-autoboot requires --stock-vendor and --stock-linux')
    if args.vendor_no_storage and not args.vendor_autoboot:
        parser.error('--vendor-no-storage requires --vendor-autoboot')
    if args.linux_bootstrap and not args.rig:
        parser.error('--linux-bootstrap requires --rig')
    if args.usb_linux and not args.linux_bootstrap:
        parser.error('--usb-linux requires --linux-bootstrap')
    if args.desktop and not args.linux_bootstrap:
        parser.error('--desktop requires --linux-bootstrap')
    if args.desktop_4k and not args.desktop:
        parser.error('--desktop-4k requires --desktop')
    if args.kernel_usb_log and not args.desktop:
        parser.error('--kernel-usb-log requires --desktop')
    if args.usb_keepalive and not args.kernel_usb_log:
        parser.error('--usb-keepalive requires --kernel-usb-log')
    if args.rig:
        args.first_stage = True
    event_slots = 1024 if args.rig else 32
    event_cursor = 0
    out_generation_addr, out_generation = None, 0
    if args.package and not args.first_stage:
        parser.error('--package requires --first-stage')
    if args.jump_test and not args.first_stage:
        parser.error('--jump-test requires --first-stage')
    if args.board and args.first_stage:
        parser.error('choose only one board image')
    board = args.board or args.first_stage
    test_elf = (ROOT / 'futo-bootloader/build/rk3539-tv-stick/qemu-rig/image.elf'
                if args.rig else ROOT / 'futo-bootloader/build/rk3539-tv-stick/first-stage/image.elf'
                if args.first_stage else ROOT / 'futo-bootloader/build/rk3539-tv-stick/rk3539-tv-stick.elf'
                if args.board else elf)
    if not board and not package.exists():
        raise SystemExit("missing the standalone package; run "
                         "make rk3539-standalone-loader RK3539_RKBIN=...")
    symbols = {}
    for line in subprocess.check_output([nm, str(test_elf)], text=True).splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[2] in ("trbs", "setup", "request", "reply", "read_reply", "rk3539_ep0_setup_generation", "rk3539_rom_entry_regs", "rk3539_read_fault_info", "rk3539_rig_out_generation", "rk3539_rig_state", "rk3539_sram_el2_result", "rig_event_pos", "events", "log_busy", "log_result", "head", "tail", "inflight", "dropped", "log_buffer", "rk3539_usb_log_put"):
            symbols[parts[2]] = int(parts[0], 16)
    trbs, setup_addr = symbols["trbs"], symbols["setup"]
    setup_generation_addr = symbols.get("rk3539_ep0_setup_generation")
    setup_generation = 0
    out_generation_addr = symbols.get('rk3539_rig_out_generation')

    # The deliverable stream: generated UsbHead header + the image record.
    if not board:
        image = package.read_bytes()
        count, offset, _ = struct.unpack_from("<BIB", image, 25)
        stream = b""
        for i in range(count):
            pos = offset + i * 57
            start, length, _ = struct.unpack_from("<III", image, pos + 45)
            stream += image[start:start + length]
        assert stream[:4] == b"RKNS" and len(stream[:2048]) == 2048

    with tempfile.TemporaryDirectory(prefix="rk3539-usb-read-") as directory:
        disk = Path(directory) / "idb.img"
        if args.package:
            packer = ROOT / 'futo-bootloader/rk/tools/pack-rk3539-standalone.py'
            spec = importlib.util.spec_from_file_location('rk3539_pack', packer)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            raw = (ROOT / ('futo-bootloader/build/rk3539-tv-stick/qemu-rig/image.bin' if args.rig else 'futo-bootloader/build/rk3539-tv-stick/first-stage/image.bin')).read_bytes()
            header, payload = module.check_package(args.package.read_bytes(), raw)
            stream = header + payload
        elif board:
            idb = Path(directory) / 'header.img'
            subprocess.run([str(ROOT / 'experiments/u-boot/tools/mkimage'), '-n', 'rk3568',
                            '-T', 'rksd', '-d', str(ROOT / 'rk3538_ddr_1184MHz_v1.03.bin'),
                            str(idb)], check=True, stdout=subprocess.DEVNULL)
            header = bytearray(idb.read_bytes()[:2048])
            offset = struct.unpack_from('<H', header, 0x78)[0]
            payload = ((ROOT / ('futo-bootloader/build/rk3539-tv-stick/qemu-rig/image.bin' if args.rig else 'futo-bootloader/build/rk3539-tv-stick/first-stage/image.bin'))
                       if args.first_stage else (ROOT / 'futo-bootloader/rk/rk3539-tv-stick.bin')).read_bytes()
            sectors = (len(payload) + 511) // 512
            payload = payload.ljust(sectors * 512, b'\0')
            struct.pack_into('<H', header, 0x7a, sectors)
            if args.first_stage:
                struct.pack_into('<I', header, 0x7c, 0xfafe4000)
            header[0x140:0x160] = hashlib.sha256(payload).digest()
            header[0x600:0x620] = hashlib.sha256(header[:0x600]).digest()
            stream = bytes(header).ljust(offset * 512, b'\0') + payload
        with disk.open("wb") as f:
            f.seek(64 * 512)
            f.write(stream)
            f.truncate(16 * 1024 * 1024)
        disk_digest = hashlib.sha256(disk.read_bytes()).digest() if args.vendor_no_storage else None
        ground = Path(directory) / "bootrom.bin"
        qmp_path = Path(directory) / "qmp.sock"
        trace = Path(directory) / 'jump-trace.log'
        serial = Path(directory) / 'uart.log'
        uart_socket = Path(directory) / 'uart.sock'
        extra = []
        if args.vendor_display_bundle or args.el3_hdmi_vop_first or args.stock_display_bl33:
            extra += ['-trace', f'enable=memory_region_ops_*,file={Path(directory) / "vendor-mmio.trace"}']
        if args.stock_tee or args.address_tee:
            extra += ['-global', 'rk3539-rkce.synthetic-keylad=true',
                      '-d', 'guest_errors,unimp,int' if args.stock_hook_rk or args.stock_hook_elf else 'guest_errors,unimp', '-D', str(Path(directory) / 'stock-tee-qemu.log')]
        linux_trace = None
        if args.linux_bootstrap:
            tiny = ROOT / 'tiny-core-linux'
            dts_path, dtb_path = Path(directory) / 'linux.dts', Path(directory) / 'linux.dtb'
            if args.desktop:
                image = (args.desktop_kernel.resolve() if args.desktop_kernel else
                         tiny / 'out/rk3539-desktop/kernel/arch/arm64/boot/Image')
                initrd = tiny / 'out/qemu-desktop/initramfs.bin'
                if args.usb_keepalive:
                    # Append a newc overlay; never modify the existing desktop image.
                    init = (tiny / 'initramfs/init').read_text()
                    marker = 'echo "<3>DESKTOP-OK" > /dev/kmsg'
                    if init.count(marker) != 1:
                        raise RuntimeError('desktop init marker changed')
                    init = init.replace(marker, marker + '\n\t\t(while :; do printf "\\n" > /dev/kmsg; sleep 1; done) &')
                    archive = bytearray()
                    def add_newc(name, mode, data):
                        name = name.encode() + b'\0'
                        fields = (1, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(name), 0)
                        archive.extend(b'070701' + ''.join(f'{v:08x}' for v in fields).encode())
                        archive.extend(name)
                        archive.extend(bytes(-len(archive) % 4))
                        archive.extend(data)
                        archive.extend(bytes(-len(archive) % 4))
                    add_newc('init', stat.S_IFREG | 0o755, init.encode())
                    add_newc('TRAILER!!!', 0, b'')
                    overlay_initrd = Path(directory) / 'keepalive-initramfs.gz'
                    overlay_initrd.write_bytes(initrd.read_bytes() + gzip.compress(archive))
                    initrd = overlay_initrd
                dtb = (args.desktop_dtb.resolve() if args.desktop_dtb else
                       tiny / 'out/rk3539-desktop/kernel/arch/arm64/boot/dts/rockchip/rk3539-evb1-ddr4-v10.dtb')
                shutil.copyfile(dtb, dtb_path)
                subprocess.run(['fdtput', '-r', str(dtb_path), '/soc/usb@fc000000'], check=True)
                subprocess.run(['fdtput', '-r', str(dtb_path), '/soc/sram@fafd0000'], check=True)
                root_cells = subprocess.check_output(['fdtget', '-t', 'u', str(dtb_path),
                    '/', '#address-cells', '/', '#size-cells'], text=True).split()
                assert root_cells in (['1', '1'], ['2', '2']), root_cells
                subprocess.run(['fdtput', '-c', str(dtb_path), '/memory@0'], check=True)
                subprocess.run(['fdtput', '-t', 's', str(dtb_path), '/memory@0', 'device_type', 'memory'], check=True)
                memory = ['0', '40000000'] if root_cells == ['1', '1'] else ['0', '0', '0', '40000000']
                subprocess.run(['fdtput', '-t', 'x', str(dtb_path), '/memory@0', 'reg', *memory], check=True)
                subprocess.run(['fdtput', '-c', str(dtb_path), '/reserved-memory/qtest-usb@1020000'], check=True)
                cells = subprocess.check_output(['fdtget', '-t', 'u', str(dtb_path),
                    '/reserved-memory', '#address-cells', '/reserved-memory', '#size-cells'], text=True).split()
                assert cells in (['1', '1'], ['2', '2']), cells
                reserve = ['1020000', '60000'] if cells == ['1', '1'] else ['0', '1020000', '0', '60000']
                subprocess.run(['fdtput', '-t', 'x', str(dtb_path), '/reserved-memory/qtest-usb@1020000',
                                'reg', *reserve], check=True)
                subprocess.run(['fdtput', str(dtb_path), '/reserved-memory/qtest-usb@1020000', 'no-map'], check=True)
                if args.kernel_usb_log:
                    subprocess.run(['fdtput', '-t', 's', str(dtb_path), '/soc/serial@fdc50000', 'status', 'okay'], check=True)
                    subprocess.run(['fdtput', '-t', 's', str(dtb_path), '/fiq-debugger', 'status', 'disabled'], check=True)
                subprocess.run(['fdtput', '-t', 's', str(dtb_path), '/chosen', 'bootargs',
                                'rdinit=/init maxcpus=1 cpuidle.off=1 clk_ignore_unused' +
                                (' earlycon=uart8250,mmio32,0xfdc50000 console=ttyS0,115200' if args.kernel_usb_log else '') +
                                (' video=HDMI-A-1:3840x2160@30' if args.desktop_4k else '')], check=True)
                prefix = [] if root_cells[0] == '1' else ['0']
                subprocess.run(['fdtput', '-t', 'x', str(dtb_path), '/chosen', 'linux,initrd-start', *prefix, 'b000000'], check=True)
                subprocess.run(['fdtput', '-t', 'x', str(dtb_path), '/chosen', 'linux,initrd-end', *prefix,
                                f'{0x0b000000 + initrd.stat().st_size:x}'], check=True)
                subprocess.run(['fdtput', '-d', str(dtb_path), '/chosen', 'stdout-path'], stderr=subprocess.DEVNULL)
            else:
                image = tiny / 'out/rk3539-tiny/kernel/arch/arm64/boot/Image'
                initrd = tiny / 'out/rk3539-tiny/initramfs.cpio.gz'
                dts = (tiny / 'dts/rk3539-tiny-qemu.dts').read_text()
                dts = dts.replace('chosen { };', 'chosen { bootargs = "rdinit=/init maxcpus=1"; '
                                  'linux,initrd-start = <0 0x0b000000>; '
                                  f'linux,initrd-end = <0 {0x0b000000 + initrd.stat().st_size:#x}>; }};')
                dts_path.write_text(dts)
                subprocess.run(['dtc', '-I', 'dts', '-O', 'dtb', '-o', str(dtb_path), str(dts_path)], check=True)
            if not args.usb_linux:
                for path, address in ((image, 0x08000000), (initrd, 0x0b000000), (dtb_path, 0x0c000000)):
                    extra += ['-device', f'loader,file={path},addr={address:#x},force-raw=on']
            linux_trace = args.linux_trace.resolve() if args.linux_trace else Path(directory) / 'linux-trace.log'
            if not args.desktop or args.linux_trace:
                extra += ['-d', 'in_asm', '-D', str(linux_trace)]

        proc = subprocess.Popen(
            [str(qemu), "-M", "rk3539,dwc3-test-host=on",
             "-device", "rk3588-otg-gadget,bus=rk3539-test-usb.0,port=1",
             "-drive", f"if=none,id=emmc,format=raw,file={disk}",
             "-display", "none", "-serial", (f"unix:{uart_socket},server=on,wait=off" if args.stock_linux else
                                                  f"file:{serial}" if args.rig and not args.no_uart else "none"), "-monitor", "none",
             "-qmp", f"unix:path={qmp_path},server=on,wait=off",
             *(['-global', 'rk3588-dw-hdmi-qp.hdmi-sink=on'] if args.vendor_display_bundle or args.el3_hdmi_late_driver or args.el3_hdmi_stock_avi or args.el3_hdmi_early_avi or args.el3_hdmi_avi_sched or args.el3_hdmi_phy_cycle or args.el3_hdmi_dither or args.el3_hdmi_stock_fb else []),
             *(['-d', 'in_asm', '-D', str(trace)] if args.jump_test else []),
             *extra,
             "-qtest", "stdio", "-qtest-log", "/dev/null"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        try:
            if args.stock_linux:
                wait_for(lambda: uart_socket.exists(), 'UART socket')
                uart = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                uart.connect(str(uart_socket))
                def capture_uart():
                    with serial.open('wb', buffering=0) as log:
                        while True:
                            data = uart.recv(4096)
                            if not data:
                                break
                            log.write(data)
                threading.Thread(target=capture_uart, daemon=True).start()
            op, rt, db = 0x200000040, 0x200001000, 0x200002000
            cmd, event, erst, dcbaa = 0x1026000, 0x1024000, 0x1025000, 0x1027000
            if args.rig:
                event = 0x1040000
            ep_ring, out_ring, in_ring = 0x102A000, 0x102B000, 0x102C000
            if args.rig:
                ep_ring, out_ring, in_ring = 0x1050000, 0x1060000, 0x1070000
            ep_buf, out_src, in_dst = 0x1030000, 0x1034000, 0x1035000
            host_offset = 0x1f000000 if args.stock_full_stick_dtb else 0
            cmd, event, erst, dcbaa = (v + host_offset for v in (cmd, event, erst, dcbaa))
            ep_ring, out_ring, in_ring = (v + host_offset for v in (ep_ring, out_ring, in_ring))
            ep_buf, out_src, in_dst = (v + host_offset for v in (ep_buf, out_src, in_dst))
            ep_off, out_off, in_off = 0, 0, 0
            out_cycle = in_cycle = 1

            # Guest readiness: EP0 enabled and the core running.
            wait_for(lambda: read(0xFC00C720) == 3 and read(0xFC00C704) >> 31,
                     "gadget DWC3 initialization")
            if args.first_stage:
                regs = struct.unpack('<6Q', read_bytes(symbols['rk3539_rom_entry_regs'], 48))
                assert regs[0:2] == (0xfafd0000, 8), regs
                assert regs[4:] == (0xfafe4000, 0xffff0000), regs
                print('PASS: first stage saved synthetic ROM entry arguments, SP and LR')

            # Bring up the synthetic xHCI host and enumerate the gadget.
            write(op, 2)
            words(erst, [event, 0, 1024 if args.rig else 64, 0])
            write(op + 0x30, dcbaa)
            write(op + 0x34, 0)
            write(op + 0x18, cmd | 1)
            write(op + 0x1C, 0)
            write(op + 0x38, 1)
            write(rt + 0x28, 1)
            write(rt + 0x30, erst)
            write(rt + 0x34, 0)
            write(rt + 0x38, event)
            write(rt + 0x3C, 0)
            write(op, 1)
            write(op + 0x400, 0x210)
            write(cmd + 12, (9 << 10) | 1)  # Enable Slot
            write(db, 0)
            wait_xhci_event(event, cmd)
            output, inp = 0x1029000 + host_offset, 0x1028000 + host_offset
            write(dcbaa + 8, output)
            write(inp + 4, 3)
            write(inp + 32, (1 << 27) | (3 << 20))
            write(inp + 36, 1 << 16)
            write(inp + 17 * 4, (64 << 16) | (4 << 3) | (3 << 1))
            write(inp + 18 * 4, ep_ring | 1)
            write(inp + 20 * 4, 8)
            if setup_generation_addr:
                wait_ep0_rearmed()  # Address Device itself sends SET_ADDRESS.
            words(cmd + 16, [inp, 0, 0, (11 << 10) | (1 << 24) | 1])  # Address Device
            write(db, 0)
            wait_xhci_event(event, cmd + 16)
            assert read(setup_addr) == 0x10500, hex(read(setup_addr))

            # GET_DESCRIPTOR(DEVICE): the probe answers with 2207:353a.
            control(0x01000680, 0x00120000, 18, ep_buf + 8)
            descriptor = read_bytes(ep_buf + 8, 18)
            assert descriptor[8:12] == bytes([0x07, 0x22, 0x3A, 0x35]), \
                descriptor.hex()
            assert descriptor[12:14] == (b'\x00\x02' if board else b'\x00\x01'), descriptor.hex()
            print("enumerated 2207:353a")

            # SET_CONFIGURATION(1): the probe enables its bulk endpoints.
            control(0x00010900, 0, 0, 0)
            wait_for(lambda: (read(0xFC00C720) & 0xF) == 0xF, "bulk endpoints enabled")

            def configure_ep(info, ring_off, avg, cmd_trb, direction):
                write(inp, 0)
                write(inp + 4, 1 | (1 << direction))
                words(inp + 32, [read(output + i * 4) for i in range(8)])
                write(inp + 32, (read(inp + 32) & ~(31 << 27)) | ((4 if direction == 4 else 3) << 27))
                write(inp + info, (512 << 16) |
                      ((6 if direction == 3 else 2) << 3) | (3 << 1))
                write(inp + ring_off, (in_ring if direction == 3 else out2_ring if direction == 4 else out_ring) | 1)
                write(inp + avg, 512)
                words(cmd_trb, [inp, 0, 0, (12 << 10) | (1 << 24) | 1])
                write(db, 0)
                wait_xhci_event(event, cmd_trb)

            configure_ep(33 * 4, 34 * 4, 36 * 4, cmd + 32, 3)
            configure_ep(25 * 4, 26 * 4, 28 * 4, cmd + 48, 2)
            if args.rig_fast_bulk:
                out2_ring = 0x1080000 + host_offset
                configure_ep(41 * 4, 42 * 4, 44 * 4, cmd + 64, 4)
            if args.first_stage:
                bulk_in(64)
                assert read_bytes(in_dst, 12)[:12] == b'Hello world\n'
                print('PASS: buffered greeting received on bulk IN')
            if args.rig:
                state = symbols['rk3539_rig_state']
                def state_words():
                    control(0x000056c0, 24 << 16, 24, ep_buf + 0x200)
                    return struct.unpack('<6I', read_bytes(ep_buf + 0x200, 24))
                def send(packet, timeout=15):
                    before = state_words()[0]
                    bulk_out(packet)
                    wait_for(lambda: state_words()[0] != before, 'rig packet processing', timeout)
                    return state_words()
                def cmd_packet(opcode, length=0):
                    return struct.pack('<4I', 0x31474b52, opcode, length, 0)
                if args.sram_el2:
                    before = read(state)
                    wait_for(lambda: read(setup_generation_addr) != setup_generation,
                             'EP0 retired before SRAM probe')
                    bulk_out(cmd_packet(11 if args.sram_el2 == 'success' else 12))
                    expected = 1 if args.sram_el2 == 'success' else 2
                    wait_for(lambda: read(symbols['rk3539_sram_el2_result']) == expected,
                             'SRAM EL2 result', 30)
                    print(f'PASS: SRAM EL2 {args.sram_el2} diagnostic reached EL3 LED reporter')
                    wait_for(lambda: read(state) == before + 1, 'SRAM EL2 return', 40)
                    control(0x000057c0, 48 << 16, 48, ep_buf + 0x100)
                    diag = struct.unpack('<6Q', read_bytes(ep_buf + 0x100, 48)[:48])
                    assert diag[0] == 2 and diag[1] == 8 and diag[2] >> 26 == 0x17 and diag[5] & 15 == 9, diag
                    print(f'PASS: SRAM EL2 {args.sram_el2} returned and EP0 diagnostic: {diag}')
                    return
                assert send(cmd_packet(2))[4] == 1
                assert send(cmd_packet(1, 60303))[4] == 1
                ddr = (ROOT / 'rk3538_ddr_1184MHz_v1.03.bin').read_bytes()
                assert len(ddr) == 60304
                assert send(cmd_packet(1, len(ddr)))[1] == 1
                assert send(cmd_packet(2))[1:5] == (1, 0, len(ddr), 1)
                def data_packet(offset, data):
                    return struct.pack('<4I', 0x32474b52, offset, len(data), 0) + data
                assert send(data_packet(1, b'x'))[1:5] == (1, 0, len(ddr), 1)
                for offset in range(0, len(ddr), 496):
                    s = send(data_packet(offset, ddr[offset:offset + 496]))
                    assert s[4] == 0
                assert s[1:4] == (2, len(ddr), len(ddr)), s
                assert read_bytes(0xfafd1000, len(ddr))[:len(ddr)] == ddr
                print('PASS: stock DDR downloaded intact; invalid commands rejected (no CRC)')
                if args.ddr_log:
                    assert send(cmd_packet(5))[4] == 0
                s = send(cmd_packet(2), timeout=120)
                assert s[5] == 1 and s[4] == 0, s
                print('PASS: stock DDR returned success in QEMU')
                if args.rig_fast_bulk:
                    import binascii
                    address = 0x08000000
                    data = bytes((i * 37) & 255 for i in range(1000))
                    assert send(struct.pack('<4I', 0x31474b52, 16, len(data), address))[1] == 7
                    begin = struct.pack('<I', len(data)) + struct.pack('>H', binascii.crc_hqx(data, 0xffff)) + b'\0\0' + struct.pack('<Q', address)
                    write_bytes(ep_buf + 0x400, begin)
                    control(0x00020c40, (16 << 16) | 0x473, 16, ep_buf + 0x400)
                    n = bulk_in(8)
                    assert read_bytes(in_dst, n) == b'RKB1\x01\0\0\0'
                    for i, chunk in enumerate((data[:512], data[512:] + bytes(24))):
                        wait_for(lambda: read(trbs + 4 * 16 + 12) == 0x813, 'bulk EP2 OUT armed')
                        write_bytes(out_src, chunk)
                        words(out2_ring + i * 16, [out_src, 0, len(chunk), (1 << 10) | (1 << 5) | 1])
                        write(db + 4, 4)
                        wait_xhci_event(event, out2_ring + i * 16)
                    n = bulk_in(8)
                    assert read_bytes(in_dst, n) == b'RKB1\x02\0\0\0'
                    assert send(cmd_packet(17))[4] == 0
                    assert read_bytes(address, len(data)) == data
                    begin = struct.pack('<I4xQ', len(data), address)
                    write_bytes(ep_buf + 0x400, begin)
                    control(0x00020d40, (16 << 16) | 0x473, 16, ep_buf + 0x400)
                    n = bulk_in(8)
                    assert read_bytes(in_dst, n) == b'RKB1\x01\0\0\0'
                    n = bulk_in(len(data))
                    assert n == len(data) and read_bytes(in_dst, n) == data
                    n = bulk_in(8)
                    assert read_bytes(in_dst, n) == b'RKB1\x02\0\0\0'
                    print('PASS: common bulk upload, CRC and full bulk readback', flush=True)
                    # Cross the 64 KiB block boundary and exercise a padded tail.
                    large_addr = address + 0x20000
                    large = bytes((i * 19 + 7) & 255 for i in range(65536 + 464))
                    assert send(struct.pack('<4I', 0x31474b52, 16, len(large), large_addr))[1] == 7
                    begin = struct.pack('<I', len(large)) + struct.pack('>H', binascii.crc_hqx(large, 0xffff)) + b'\0\0' + struct.pack('<Q', large_addr)
                    write_bytes(ep_buf + 0x400, begin)
                    control(0x00020c40, (16 << 16) | 0x473, 16, ep_buf + 0x400)
                    n = bulk_in(8)
                    assert read_bytes(in_dst, n) == b'RKB1\x01\0\0\0'
                    large_src = 0x10a0000 + host_offset
                    for i, chunk in enumerate((large[:65536], large[65536:] + bytes(48)), 2):
                        wait_for(lambda: read(trbs + 4 * 16 + 12) == 0x813, 'bulk EP2 OUT armed')
                        write_bytes(large_src, chunk)
                        words(out2_ring + i * 16, [large_src, 0, len(chunk), (1 << 10) | (1 << 5) | 1])
                        write(db + 4, 4)
                        wait_xhci_event(event, out2_ring + i * 16)
                    n = bulk_in(8)
                    assert read_bytes(in_dst, n) == b'RKB1\x02\0\0\0'
                    assert send(cmd_packet(17))[4] == 0
                    write_bytes(ep_buf + 0x400, struct.pack('<I4xQ', len(large), large_addr))
                    control(0x00020d40, (16 << 16) | 0x473, 16, ep_buf + 0x400)
                    n = bulk_in(8)
                    assert read_bytes(in_dst, n) == b'RKB1\x01\0\0\0'
                    in_dst = 0x10c0000 + host_offset
                    for offset, size in ((0, 65536), (65536, 464)):
                        assert bulk_in(size) == size
                        got = bytes.fromhex(qtest(f'read {in_dst:#x} {size:#x}').removeprefix('0x'))
                        assert got == large[offset:offset + size]
                    n = bulk_in(8)
                    assert read_bytes(in_dst, n) == b'RKB1\x02\0\0\0'
                    print('PASS: bulk transfer across 64 KiB boundary with full readback', flush=True)
                    # No DMA or data disclosure for an uncommitted range.
                    write_bytes(ep_buf + 0x400, struct.pack('<I4xQ', 512, address + 0x10000))
                    control(0x00020d40, (16 << 16) | 0x473, 16, ep_buf + 0x400)
                    n = bulk_in(8)
                    assert read_bytes(in_dst, n) == b'RKB1\x03\0\0\0'
                    # CRC failure must not commit a region or permit handoff.
                    bad_addr = address + 0x10000
                    assert send(struct.pack('<4I', 0x31474b52, 16, 512, bad_addr))[1] == 7
                    write_bytes(ep_buf + 0x400, struct.pack('<I', 512) + b'\0\0\0\0' + struct.pack('<Q', bad_addr))
                    control(0x00020c40, (16 << 16) | 0x473, 16, ep_buf + 0x400)
                    n = bulk_in(8)
                    assert read_bytes(in_dst, n) == b'RKB1\x01\0\0\0'
                    wait_for(lambda: read(trbs + 4 * 16 + 12) == 0x813, 'bulk EP2 OUT armed')
                    write_bytes(out_src, bytes([0x55]) * 512)
                    words(out2_ring + 64, [out_src, 0, 512, (1 << 10) | (1 << 5) | 1])
                    write(db + 4, 4)
                    wait_xhci_event(event, out2_ring + 64)
                    n = bulk_in(8)
                    assert read_bytes(in_dst, n) == b'RKB1\x05\0\0\0'
                    assert send(cmd_packet(17))[4] == 1
                    print('PASS: uncommitted read rejected and bad CRC cannot commit', flush=True)
                    return
                if args.address_protocol:
                    def address_cmd(op, length, address):
                        return struct.pack('<4I', 0x31474b52, op, length, address)
                    if not args.vendor_display_bundle:
                        assert send(address_cmd(16, 0, 0x700000))[4] == 1
                        assert send(address_cmd(16, 16, 0xfffffff8))[4] == 1
                        assert send(address_cmd(16, 16, 0x700000))[1] == 7
                        assert send(cmd_packet(17))[4] == 1
                        assert send(data_packet(1, b'x'))[4] == 1
                        assert send(data_packet(0, b'0123456789abcdef'))[1] == 8
                        jump = lambda entry: struct.pack('<4I5Q', 0x31474b52, 19, 0, 0, entry, 0, 0, 0, 0)
                        assert send(jump(0x700000))[4] == 1  # FINISH required
                        assert send(cmd_packet(17))[4] == 0
                        assert send(jump(0x700001))[4] == 1  # unaligned
                        assert send(jump(0x800000))[4] == 1  # not uploaded
                        assert send(address_cmd(16, 4, 0x700008))[4] == 1
                        assert send(address_cmd(18, 8, 0x700000))[4] == 1
                        assert send(struct.pack('<4I', 0x31474b52, 13, 1, 0))[4] == 1
                        assert read_bytes(0x700000, 16) == b'0123456789abcdef'
                        print('PASS: address transfer, finish and rejection checks', flush=True)
                    if args.address_registers:
                        asm = Path(directory) / 'jump-registers.S'
                        obj = Path(directory) / 'jump-registers.o'
                        binary = Path(directory) / 'jump-registers.bin'
                        asm.write_text('.text\n movz x9, #0x4000\n movk x9, #0x3d6, lsl #16\n stp x0, x1, [x9]\n stp x2, x3, [x9, #16]\n b .\n')
                        subprocess.run(['aarch64-linux-gnu-as', '-o', str(obj), str(asm)], check=True)
                        subprocess.run(['aarch64-linux-gnu-objcopy', '-O', 'binary', str(obj), str(binary)], check=True)
                        code = binary.read_bytes()
                        assert send(address_cmd(16, len(code), 0x200000))[4] == 0
                        assert send(data_packet(0, code))[4] == 0
                        assert send(cmd_packet(17))[4] == 0
                        values = (0x1122334455667788, 0x123456789abcdef0, 0xdeadbeef12345678, 0xfedcba9876543210)
                        bulk_out(struct.pack('<4I5Q', 0x31474b52, 19, 0, 0, 0x200000, *values))
                        wait_for(lambda: struct.unpack('<4Q', read_bytes(0x3d64000, 32)) == values, 'jump register values')
                        print('PASS: generic jump delivered all four 64-bit registers', flush=True)
                        return
                    if args.address_boot:
                        elf = (ROOT / 'experiments/rk3538/bl31/rk3538_bl31_v1.04.elf').read_bytes()
                        bl33 = (args.arm32_uboot if args.address_arm32 else ROOT / 'build/rk3539/u-boot.bin').read_bytes()
                        dtb = (args.arm32_uboot_dtb if args.address_arm32 else ROOT / 'build/rk3539/rk3539.dtb').read_bytes()
                        payloads = ((0, 0x40000, elf[0x1000:0x1a1da]),
                                    (1, 0xfaff0000, elf[0x1b000:0x1cd9c]),
                                    (2, 0x200000, bl33 + bytes(-len(bl33) % 8) + dtb))
                        if args.address_tee:
                            payloads += ((4, 0x8400000, (ROOT / 'experiments/rk3538/bl32/rk3538_bl32_v1.05.bin').read_bytes()),)
                        if args.address_arm32:
                            payloads += ((5, 0x10000800, args.arm32_kernel.read_bytes()),
                                         (6, 0x7000000, args.arm32_initramfs.read_bytes()),
                                         (7, 0xa100000, args.arm32_dtb.read_bytes()))
                        if args.vendor_display_bundle:
                            bundle = args.vendor_display_bundle
                            payloads = tuple((name, address, (bundle / name).read_bytes()) for name, address in (
                                ('bl31.bin', 0x40000), ('pmu.bin', 0xfaff0000), ('uboot.bin', 0x200000),
                                ('bl32.bin', 0x8400000), ('service.bin', 0x700000),
                                ('logo.bmp', 0x10000000), ('recovery.bin', 0x11000000)))
                            if args.vendor_direct_el3:
                                payloads = tuple(p for p in payloads if p[0] in ('uboot.bin', 'logo.bmp', 'recovery.bin'))
                                if args.vendor_direct_console:
                                    payloads += (('console-buffer.bin', 0x12000000, (bundle / 'console-buffer.bin').read_bytes()),)
                                if args.vendor_direct_security:
                                    payloads += (('security.bin', 0x700000, (bundle / 'security.bin').read_bytes()),)
                        for role, address, data in payloads:
                            assert send(address_cmd(16, len(data), address))[4] == 0
                            for offset in range(0, len(data), 496):
                                seq = read(state)
                                bulk_out(data_packet(offset, data[offset:offset + 496]))
                                wait_for(lambda: read(state) != seq, 'address payload packet')
                                assert read(state + 16) == 0
                            assert send(cmd_packet(17))[4] == 0
                            digest = hashlib.sha256()
                            for offset in range(0, len(data), 65536):
                                size = min(65536, len(data) - offset)
                                digest.update(bytes.fromhex(qtest(f'read {address + offset:#x} {size:#x}').removeprefix('0x')))
                            assert digest.digest() == hashlib.sha256(data).digest(), f'address payload {role} mismatch'
                            print(f'PASS: OTG payload {role} verified at {address:#x} ({len(data)} bytes)', flush=True)
                        params = [0] * 64
                        params[0:6] = [0x300103, 0x03d60040, 0x03d600e0, 0x03d60058, 0x03d60088, 0x03d60070]
                        params[6] = params[9] = params[12] = 0x180102
                        params[15:18] = [0x100580101, 0x200000, 0x3c9]
                        params[26:29] = [0x580101, 0x8400000 if args.address_tee else 0, 0x3c5]
                        param_bytes = struct.pack('<64Q', *params)
                        if args.vendor_display_bundle:
                            assert param_bytes == (args.vendor_display_bundle / 'params.bin').read_bytes()
                        assert send(address_cmd(16, len(param_bytes), 0x03d60010))[4] == 0
                        assert send(data_packet(0, param_bytes[:496]))[4] == 0
                        assert send(data_packet(496, param_bytes[496:]))[4] == 0
                        assert send(cmd_packet(17))[4] == 0
                        assert read_bytes(0x03d60010, len(param_bytes)) == param_bytes
                        for offset in range(0, len(param_bytes), 128):
                            address = 0x03d60010 + offset
                            part = param_bytes[offset:offset + 128]
                            control(((address & 0xffff) << 16) | 0x52c0,
                                    ((len(part) + 1) << 16) | (address >> 16),
                                    len(part) + 1, ep_buf + 0x100)
                            assert read_bytes(ep_buf + 0x100, len(part) + 1)[:len(part) + 1] == b'\0' + part
                        wait_for(lambda: read(setup_generation_addr) != setup_generation, 'EP0 retired before BL31 entry')
                        bulk_out(struct.pack('<4I5Q', 0x31474b52, 19, 0, 0,
                                             0x700000 if args.vendor_direct_security else 0x200000 if args.vendor_direct_el3 else 0x40000,
                                             0 if args.vendor_direct_el3 else 0x03d60010, 0, 0, 0))
                        if args.vendor_display_bundle:
                            try:
                                wait_for(lambda: read(0x3de40000) == 0x3539, 'vendor display recovery', 120)
                                if args.vendor_display_trace_output:
                                    magic, count, dropped, _ = struct.unpack('<4I', read_bytes(0x13000000, 16))
                                    assert magic == 0x35395452 and 0 < count <= 4096 and not dropped, (magic, count, dropped)
                                    entries = list(struct.iter_unpack('<II', read_bytes(0x13000010, count * 8)))
                                    for start, end in ((0xfdbe0000, 0xfdbf0000), (0xfdb00000, 0xfdb20000), (0xfdb80000, 0xfdb81000)):
                                        assert any(start <= addr < end for addr, value in entries), hex(start)
                                    args.vendor_display_trace_output.write_text(''.join(f'{addr:08x} {value:08x}\n' for addr, value in entries))
                                    print(f'PASS: captured {count} U-Boot display wrapper writes without overflow', flush=True)
                                output = serial.read_bytes()
                                if args.vendor_full_rk_display:
                                    assert b'VOP VP0 enable Esmart0' not in output and b'Inno HDMI PHY Power On' not in output, 'U-Boot display initialization unexpectedly ran'
                                elif args.vendor_rk_vop:
                                    assert b'VOP VP0 enable Esmart0' not in output and b'Inno HDMI PHY Power On' in output, output[-4000:]
                                elif not args.vendor_rk_driver:
                                    assert b'VOP VP0 enable Esmart0' in output and b'Inno HDMI PHY Power On' in output, output[-4000:]
                                    if args.vendor_rk_vop_plane:
                                        assert b'VP0 set crtc_clock to 148500KHz' in output and b'rk ESmart0 plane programmed' in output, output[-4000:]
                                else:
                                    assert b'RK-BL33-ENTER' in output and b'RK-BL33-RESULT' in output, output[-4000:]
                                snapshot = bytearray()
                                terminator = b'UBOOT-CONSOLE-END\n' if args.vendor_direct_console else b'VENDOR-SNAPSHOT-END\n'
                                while not (re.search(rb'RK-BL33-RESULT (?:[0-9a-f]{8}[ \n]){16}', snapshot)
                                           if args.vendor_rk_driver else terminator in snapshot):
                                    count = bulk_in(512)
                                    assert count, 'empty vendor snapshot transfer'
                                    snapshot.extend(read_bytes(in_dst, count)[:count])
                                    assert len(snapshot) < 8192, snapshot
                                if args.vendor_rk_driver:
                                    match = re.search(rb'RK-BL33-RESULT ((?:[0-9a-f]{8}[ \n]){16})', snapshot)
                                    assert match, snapshot
                                    if args.vendor_rk_minimal:
                                        assert b'RK-BL33-ENTER\n' in snapshot and b'RK-MINIMAL-DONE\n' in snapshot, snapshot
                                    record = [int(x, 16) for x in match.group(1).split()]
                                    assert record[0] == 0x524b4844 and record[7] == 0, record
                                    print('PASS: rk BL33 HDMI result:', record, flush=True)
                                else:
                                    assert b'VENDOR-SNAPSHOT-BEGIN\n' in snapshot and b'fdbe0304=' in snapshot, snapshot
                                    if args.vendor_direct_console:
                                        assert b'UBOOT-CONSOLE-BEGIN\n' in snapshot and b'Inno HDMI PHY Power On' in snapshot, snapshot
                                        print('PASS: buffered vendor display console delivered over USB', flush=True)
                                print('PASS: vendor display snapshot delivered over USB', flush=True)
                                if args.vendor_esmart0_control:
                                    assert b'rk ESmart0 plane programmed' not in output, output[-4000:]
                                    assert b'VP0 set crtc_clock to 148500KHz' in output, output[-4000:]
                                    regs = dict((int(a, 16), int(v, 16)) for a, v in re.findall(rb'([0-9a-f]{8})=([0-9a-f]{8})\n', snapshot))
                                    for offset in (0x1800, 0x1804, 0x1808, 0x181c, 0x1828, 0x1830, 0x1834, 0x183c, 0x18f4):
                                        addr = 0xfdbe0000 + offset
                                        assert regs[addr] == read(addr), hex(addr)
                                        print(f'Native ESmart0 {addr:08x}={regs[addr]:08x}', flush=True)
                                    assert regs[0xfdbe181c] == 640
                                    assert regs[0xfdbe1820] == 0x0167027f and regs[0xfdbe1824] == 0x0437077f
                                    print('PASS: native U-Boot ESmart0 control returned the expanded snapshot', flush=True)
                                mmio = (Path(directory) / 'vendor-mmio.trace').read_text(errors='replace')
                                if args.vendor_full_resolution_logo:
                                    assert read(0xfdbe1820) == (1079 << 16) | 1919, 'VOP source is not 1920x1080'
                                    assert read(0xfdbe1824) == (1079 << 16) | 1919, 'VOP destination is not 1920x1080'
                                    print('PASS: U-Boot VOP framebuffer source and destination are 1920x1080', flush=True)
                                if args.vendor_full_rk_display:
                                    writes = []
                                    for line in mmio.splitlines():
                                        match = re.search(r'memory_region_ops_write.*addr (0x[0-9a-f]+) value (0x[0-9a-f]+)', line)
                                        if match:
                                            writes.append(tuple(int(v, 16) for v in match.groups()))
                                    for addr, mask, val in ((0xfd000350, 0xffff, 0x0140),
                                                            (0xfdb008e0, 1, 1), (0xfdb00864, 0x300, 0x200)):
                                        assert any(a == addr and v & mask == val for a, v in writes), f'rk display write missing: {addr:#x}'
                                    assert any(a == 0xfdbe1810 for a, _ in writes), 'rk VOP setup missing'
                                    print('PASS: rk clock, QP HDCP and VOP writes observed', flush=True)
                                    if args.vendor_full_rk_hybrid_sequence:
                                        pll = (0xfdb8028c, 99)  # pre-PLL feedback divider
                                        assert writes.count(pll) == 2, 'expected two PHY pre-PLL programming passes'
                                        sequence = ((0xfd060300, 0xc0004000), pll,
                                                    (0xfdbe0304, 0x80100033), (0xfdbe0cfc, 0x10001),
                                                    (0xfdbe0c00, 0x0006000f), (0xfdb802c8, 0), pll,
                                                    (0xfdb00968, 0), (0xfdb802c8, 0xf), (0xfdb00aac, 2))
                                        cursor = iter(writes)
                                        for expected in sequence:
                                            assert any(entry == expected for entry in cursor), f'hybrid sequence missing or out of order: {expected!r}'
                                        assert (0xfd060a00, 0x00200020) not in writes, 'extra VP0 reset pulse'
                                        print('PASS: rk hybrid PLL, VP0 commit/enable and TMDS order', flush=True)
                                    if args.vendor_full_rk_vop_coherency:
                                        for off in (0x620, 0x630, 0x640, 0x650, 0x680):
                                            assert tuple(read(0xfdbe0000 + off + i * 4) for i in range(4)) == (0xff01a0, 0xff0060, 0x20, 0x74)
                                        print('PASS: rk single-plane mixer configured', flush=True)
                                if args.vendor_omit_qp_hdcp_writes:
                                    for line in mmio.splitlines():
                                        match = re.search(r'memory_region_ops_(?:read|write).*addr (0x[0-9a-f]+)', line)
                                        if match:
                                            assert int(match.group(1), 16) not in (0xfdb00864, 0xfdb008e0), 'excluded QP access observed'
                                    print('PASS: stock QP setup omitted both HDCP-related accesses', flush=True)
                                if args.vendor_rk_qp:
                                    writes = []
                                    for line in mmio.splitlines():
                                        match = re.search(r'memory_region_ops_write.*addr (0x[0-9a-f]+) value (0x[0-9a-f]+)', line)
                                        if match:
                                            writes.append(tuple(int(v, 16) for v in match.groups()))
                                    if args.vendor_rk_vop:
                                        assert [v for a, v in writes if a == 0xfdbe0304] == [0x80100033], 'unexpected VP0 route writes'
                                        vop = [(0xfdbe0604, 1), (0xfdbe1820, (359 << 16) | 639),
                                               (0xfdbe0304, 0x80100033), (0xfdbe0cfc, 0x10001),
                                               (0xfdbe0c00, 0x6000f), (0xfdb008e0, 1)]
                                        cursor = iter(writes)
                                        for expected in vop:
                                            assert any(entry == expected for entry in cursor), f'rk VOP sequence missing or out of order: {expected!r}'
                                        assert read(0xfdbe1820) == (359 << 16) | 639
                                        assert read(0xfdbe1824) == (1079 << 16) | 1919
                                        print('PASS: rk VOP replaces U-Boot scanout with the same 640x360 source and 1920x1080 output', flush=True)
                                    if args.vendor_rk_vop_plane:
                                        native_ctrl0 = b'rk ESmart0 plane programmed (enable last) (native CTRL0)' in output
                                        plane = {0x1800: 0 if native_ctrl0 else 4, 0x1804: 0x9080, 0x1810: 0x00400001,
                                                 0x181c: 640, 0x1820: 0x0167027f, 0x1824: 0x0437077f,
                                                 0x1828: 0, 0x1830: 0x59, 0x1834: 0x552c553e}
                                        commit = next(i for i, (a, v) in enumerate(writes) if a == 0xfdbe0cfc and v & 1
                                                      and any(e == (0xfdbe1810, 0x00400001) for e in writes[:i]))
                                        for offset, value in plane.items():
                                            addr = 0xfdbe0000 + offset
                                            last = next((i, v) for i, (a, v) in reversed(list(enumerate(writes))) if a == addr)
                                            assert last[0] < commit and last[1] == value and read(addr) == value, (hex(addr), last, hex(value))
                                        assert any(a == 0xfdbe0c00 and not v & (1 << 31) for a, v in writes[commit + 1:])
                                        if b'rk ESmart0 plane programmed (enable last)' in output:
                                            enables = [i for i, (a, v) in enumerate(writes[:commit]) if a == 0xfdbe1810 and v & 1]
                                            assert len(enables) == 1, enables
                                            enable = enables[0]
                                            for offset in (0x181c, 0x1820, 0x1824, 0x1830, 0x1834):
                                                addr = 0xfdbe0000 + offset
                                                assert not any(a == addr for a, _ in writes[enable + 1:commit]), hex(addr)
                                                assert (addr, plane[offset]) in writes[:enable], hex(addr)
                                                assert f'{addr:08x}={plane[offset]:08x}\n'.encode() in snapshot, snapshot
                                            assert all(v == 640 for a, v in writes[:enable] if a == 0xfdbe181c)
                                            print('PASS: final ESmart0 pitch, dimensions and scaler precede the only enable; USB readback matches', flush=True)
                                        if native_ctrl0:
                                            assert b'fdbe1800=00000000\n' in snapshot
                                            print('PASS: rk plane uses native ESmart0 CTRL0=0', flush=True)
                                        print('PASS: native U-Boot clock and VP0 commit retained with rk ESmart0 plane programming', flush=True)
                                    avi = [(0xfdb00be0, 0x000d0200), (0xfdb00be4, 0x00281027),
                                           (0xfdb00be8, 16), (0xfdb00bec, 0), (0xfdb00bf0, 0)]
                                    expected_qp = [(0xfdb00960, 0), (0xfdb00968, 0), (0xfdb00aa8, 0)]
                                    if args.vendor_rk_qp_flt_reset:
                                        expected_qp.insert(0, (0xfdb00160, 0))
                                    if args.vendor_rk_qp_uboot_packets:
                                        expected_qp += avi + [(0xfdb00bc0 + i * 4, 0) for i in range(8)] + [(0xfdb00aac, 2)]
                                    else:
                                        expected_qp += [(0xfdb00aac, 2)] + avi
                                    cursor = iter(writes)
                                    assert all(any(entry == expected for entry in cursor) for expected in expected_qp), 'rk QP packet/link sequence missing or out of order'
                                    if args.vendor_rk_qp_flt_reset:
                                        print('PASS: FLT_CONFIG0 reset before TMDS configuration', flush=True)
                                    if args.vendor_rk_qp_hdcp:
                                        assert any(a == 0xfdb008e0 and v & 1 for a, v in writes), 'HDCP bypass write missing'
                                        assert any(a == 0xfdb00864 and v & 0x300 == 0x200 for a, v in writes), 'HDCP rekey write missing'
                                    else:
                                        assert not any(a in (0xfdb00864, 0xfdb008e0) for a, _ in writes), 'excluded TX register written'
                                    if args.vendor_rk_qp_uboot_packets:
                                        packet_writes = [(0xfdb00bc0 + i * 4, 0) for i in range(8)]
                                        cursor = iter(writes)
                                        assert all(any(entry == expected for entry in cursor) for expected in packet_writes), 'U-Boot vendor packet slot initialization missing or out of order'
                                        print('PASS: U-Boot vendor packet slots initialized', flush=True)
                                    print('PASS: rk QP link/packet sequence and selected HDCP access policy verified', flush=True)
                                if args.vendor_rk_qp_clock:
                                    writes = []
                                    for line in mmio.splitlines():
                                        match = re.search(r'memory_region_ops_write.*addr (0x[0-9a-f]+) value (0x[0-9a-f]+)', line)
                                        if match:
                                            writes.append(tuple(int(v, 16) for v in match.groups()))
                                    expected_clock = [(0xfd000350, 0x0fc00140), (0xfd000808, 0x00400000),
                                                      (0xfd000818, 0x000c0000), (0xfd060304, 0x40000000),
                                                      (0xfd060800, 0x78380000), (0xfd070804, 0x04000000),
                                                      (0xfd060a00, 0x3c183c18), (0xfd070a04, 0x00200020),
                                                      (0xfd060a00, 0x3c180000), (0xfd070a04, 0x00200000),
                                                      (0xfd060300, 0xc0004000), (0xfd060a00, 0x00200020),
                                                      (0xfd060a00, 0x00200000)]
                                    cursor = iter(writes)
                                    assert all(any(entry == expected for entry in cursor) for expected in expected_clock), 'rk clock/reset sequence missing or out of order'
                                    for addr, mask, expected in ((0xfd000350, 0x0fc0, 0x0140),
                                                                 (0xfd060300, 0xc000, 0x4000),
                                                                 (0xfd060800, 0x7838, 0)):
                                        known = value = 0
                                        for a, v in writes:
                                            if a == addr:
                                                update = v >> 16
                                                value = (value & ~update) | (v & update)
                                                known |= update
                                        assert known & mask == mask and value & mask == expected, (hex(addr), hex(known), hex(value))
                                    expected_qp = [(0xfdb00960, 0), (0xfdb00968, 0),
                                                   (0xfdb00aa8, 0), (0xfdb00aac, 2),
                                                   (0xfdb00be0, 0x000d0200), (0xfdb00be4, 0x00281027),
                                                   (0xfdb00be8, 16), (0xfdb00bec, 0), (0xfdb00bf0, 0)]
                                    cursor = iter(writes)
                                    assert all(any(entry == expected for entry in cursor) for expected in expected_qp), 'rk QP packet/link sequence missing or out of order'
                                    assert not any(a in (0xfdb00864, 0xfdb008e0) for a, _ in writes), 'excluded TX register written'
                                    print('PASS: rk display clock/reset and QP sequences executed; faulting TX writes absent', flush=True)
                                if args.vendor_rk_phy:
                                    phy = []
                                    for line in mmio.splitlines():
                                        match = re.search(r'memory_region_ops_write.*addr (0x[0-9a-f]+) value (0x[0-9a-f]+)', line)
                                        if match:
                                            address, value = (int(v, 16) for v in match.groups())
                                            if 0xfdb80000 <= address < 0xfdb81000:
                                                phy.append(((address - 0xfdb80000) // 4, value))
                                    expected = [(2, 0x81), (0xb2, 0), (0xbe, 0),
                                                (0xb0, 4), (0xcc, 15), (0xa0, 0),
                                                (0xa1, 1), (0xa2, 0xf0), (0xa3, 99),
                                                (0xa4, 0x15), (0xa5, 0x41), (0xa6, 0x42),
                                                (0xd1, 0), (0xd2, 0), (0xd3, 0)]
                                    assert any(phy[i:i + len(expected)] == expected for i in range(len(phy))), 'rk PHY pre-PLL write sequence absent'
                                    power = [(0xab, 1), (0xad, 0), (0xaa, 0x0e), (0xac, 10),
                                             (0xbf, 0x24), (0xc0, 0x44)]
                                    assert any(phy[i:i + len(power)] == power for i in range(len(phy))), 'rk PHY power-on sequence absent'
                                    print('PASS: original rk PHY pre-PLL and power-on sequences present in U-Boot', flush=True)
                                if not args.vendor_rk_minimal:
                                    assert "name 'rk3588.vop2'" in mmio, 'MMIO trace missing VOP traffic'
                                storage = ((0xfdd00000, 0xfdd20000), (0xfde00000, 0xfde40000))
                                for line in mmio.splitlines():
                                    match = re.search(r'memory_region_ops_(?:read|write).*addr (0x[0-9a-f]+)', line)
                                    if match:
                                        address = int(match.group(1), 16)
                                        assert not any(start <= address < end for start, end in storage), line
                                print('PASS: no checked storage-controller MMIO access in QEMU trace', flush=True)
                                with socket.socket(socket.AF_UNIX) as sock:
                                    sock.settimeout(30)
                                    sock.connect(str(qmp_path))
                                    with sock.makefile('rwb') as qmp:
                                        qmp.readline()
                                        qmp.write(b'{"execute":"qmp_capabilities"}\n'); qmp.flush()
                                        assert 'return' in json.loads(qmp.readline())
                                        if args.vendor_direct_el3:
                                            screenshot = Path(directory) / 'vendor-el3.ppm'
                                            request = {'execute': 'screendump', 'arguments': {
                                                'filename': str(screenshot), 'device': 'hdmi'}}
                                            qmp.write((json.dumps(request) + '\n').encode()); qmp.flush()
                                            while True:
                                                reply = json.loads(qmp.readline())
                                                if 'event' not in reply:
                                                    assert 'return' in reply, reply
                                                    break
                                            with screenshot.open('rb') as image:
                                                assert image.readline().strip() == b'P6'
                                                width, height = map(int, image.readline().split())
                                                assert image.readline().strip() == b'255'
                                                pixels = image.read()
                                            assert (width, height) == (1920, 1080), (width, height)
                                            assert len(pixels) == width * height * 3
                                            red = sum(pixels[i:i + 3] == b'\xff\x00\x00'
                                                      for i in range(0, len(pixels), 3))
                                            green = sum(pixels[i:i + 3] == b'\x00\xff\x00'
                                                        for i in range(0, len(pixels), 3))
                                            minimum = width * height // (10 if args.vendor_full_rk_display else 4)
                                            assert red > minimum and green > minimum, (red, green)
                                            print(f'PASS: EL3 display: {width}x{height}, red={red}, green={green}', flush=True)
                                        control(0x00005340, 0, 0, 0)
                                        while json.loads(qmp.readline()).get('event') != 'RESET':
                                            pass
                                print('PASS: vendor display initialization and host recovery reset', flush=True)
                            finally:
                                if serial.exists():
                                    print('Vendor UART tail:', serial.read_bytes()[-3000:].decode(errors='replace'), flush=True)
                            return
                        if args.address_arm32:
                            try:
                                marker = b'RK3539-KMS-' if args.arm32_kms else b'RK3539-ARM32-INIT'
                                wait_for(lambda: serial.exists() and marker in serial.read_bytes(), 'ARM32 init/KMS', 180)
                                if args.arm32_kms:
                                    assert b'RK3539-KMS-OK' in serial.read_bytes(), 'ARM32 KMS reported failure'
                                with socket.socket(socket.AF_UNIX) as sock:
                                    sock.settimeout(10)
                                    sock.connect(str(qmp_path))
                                    with sock.makefile('rwb') as qmp:
                                        qmp.readline()
                                        for request in ({'execute': 'qmp_capabilities'}, {'execute': 'screendump', 'arguments': {'filename': str(args.arm32_screenshot.resolve()), 'device': 'hdmi'}}):
                                            qmp.write((json.dumps(request) + '\n').encode()); qmp.flush()
                                            while True:
                                                reply = json.loads(qmp.readline())
                                                if 'event' not in reply:
                                                    assert 'return' in reply, reply
                                                    break
                                if args.arm32_kms:
                                    with args.arm32_screenshot.open('rb') as image_file:
                                        magic = image_file.readline().strip()
                                        width, height = map(int, image_file.readline().split())
                                        depth = image_file.readline().strip()
                                        pixels = image_file.read()
                                    assert magic == b'P6' and depth == b'255' and len(pixels) == width * height * 3
                                    assert pixels.count(b'\x1e\x6f\xb3') > width * height // 4
                                    assert pixels.count(b'\xff\xff\xff') > width * height // 4
                                    print(f'PASS: OTG-staged ARM32 HDMI test pattern visible at {width}x{height}', flush=True)
                                else:
                                    print('PASS: OTG-staged ARM32 init reached; HDMI screenshot captured (content not yet assessed)', flush=True)
                            finally:
                                if serial.exists():
                                    args.arm32_log.write_bytes(serial.read_bytes())
                            return
                        wait_for(lambda: serial.exists() and b'=> ' in serial.read_bytes(), 'address-loaded U-Boot prompt', 120)
                        if args.address_tee:
                            assert b'OP-TEE' in serial.read_bytes()
                        print('PASS: host-loaded BL31 parameters and generic jump reached U-Boot', flush=True)
                    if not args.address_boot and not args.address_registers:
                        # Selection alone must accept an address outside the former windows;
                        # do not actually write to an unknown physical address.
                        assert send(address_cmd(16, 4, 0xfafe4000))[1] == 7
                        print('PASS: unrestricted address selection', flush=True)
                    return
                if args.stock_regions:
                    elf = (ROOT / 'experiments/rk3538/bl31/rk3538_bl31_v1.04.elf').read_bytes()
                    bl33_dir = args.stock_uboot_dir or ROOT / ('build/rk3539/ram-fit' if args.stock_auto_fit else 'build/rk3539')
                    bl33 = (bl33_dir / 'u-boot.bin').read_bytes()
                    dtb = (bl33_dir / 'rk3539.dtb').read_bytes()
                    regions = (elf[0x1000:0x1a1da], elf[0x1b000:0x1cd9c],
                               bl33 + bytes(-len(bl33) % 8) + dtb)
                    if args.stock_display_bl33:
                        candidate = (args.stock_display_bl33 / 'uboot.bin').read_bytes()
                        assert 0x1000 < len(candidate) <= 0x400000
                        regions = (regions[0], regions[1], candidate)
                    if args.stock_hook_elf:
                        extended = args.stock_hook_elf.read_bytes()
                        assert extended[:4] == b'\x7fELF' and struct.unpack_from('<H', extended, 56)[0] == 4
                        ph = struct.unpack_from('<IIQQQQQQ', extended, 64 + 3 * 56)
                        assert ph[0:2] == (1, 5) and ph[3:5] == (0x700000, 0x700000)
                        elf_service = extended[ph[2]:ph[2] + ph[5]]
                        assert len(elf_service) == ph[5] and len(elf_service) <= 0x1000
                        obj = Path(directory) / 'elf-probe.o'
                        linked = Path(directory) / 'elf-probe.elf'
                        binary = Path(directory) / 'elf-probe.bin'
                        subprocess.run(['aarch64-linux-gnu-as', '-o', str(obj), str(ROOT / 'scripts/rk3539-bl31-hook-payload.S')], check=True)
                        subprocess.run(['aarch64-linux-gnu-ld', '-Ttext', '0x200000', '-o', str(linked), str(obj)], check=True)
                        subprocess.run(['aarch64-linux-gnu-objcopy', '-O', 'binary', str(linked), str(binary)], check=True)
                        regions = (extended[0x1000:0x1a1da], extended[0x1b000:0x1cd9c],
                                   regions[2] if args.stock_retain_linux else binary.read_bytes().ljust(0x1001, b'\0'))
                    if args.stock_bl33_probe:
                        assert args.stock_hook_elf and args.stock_retain_gadget and args.stock_tee and not args.stock_linux
                        regions = (regions[0], regions[1], args.stock_bl33_probe.read_bytes().ljust(0x1001, b'\0'))
                    if args.stock_vendor:
                        disk_image = ROOT / 'images/rk3539/s13-android-emmc.img'
                        def vendor_blob(offset, size, expected):
                            with disk_image.open('rb') as f:
                                f.seek(0x800000 + offset)
                                data = f.read(size)
                            assert hashlib.sha256(data).hexdigest() == expected
                            return data
                        vendor_uboot = vendor_blob(0x1200, 0x169b08, '8757ef2711eafcdf4d0eb952f4f68d34e60da3b0a86b616ae86428a19dcd6a8f')
                        if args.vendor_autoboot:
                            old = b'bootcmd=boot_android ${devtype} ${devnum};boot_fit;run distro_bootcmd;'
                            new = b'bootcmd=booti 4000000 7000000:141a19 3000000'
                            assert vendor_uboot.count(old + b'\0') == 1 and len(new) <= len(old)
                            vendor_uboot = vendor_uboot.replace(old + b'\0', new.ljust(len(old), b' ') + b'\0')
                        vendor_dtb = vendor_blob(0x21ae00, 0x1c47, '1068d9979d9e37c05c0b7e077b7762542b70323b6e9d541523b5eb6b584a5505')
                        if args.vendor_no_storage:
                            vendor_dtb_path = Path(directory) / 'vendor-nostorage.dtb'
                            vendor_dtb_path.write_bytes(vendor_dtb)
                            for node in ('/soc/mmc@fde10000', '/soc/spi@fde20000', '/soc/nand-controller@fde30000'):
                                subprocess.run(['fdtput', '-t', 's', str(vendor_dtb_path), node, 'status', 'disabled'], check=True)
                            vendor_dtb = vendor_dtb_path.read_bytes()
                        regions = (vendor_blob(0x16ae00, 0x18fe2, '1680b69539a902554d30db8b45c8d39ebf91b00dc4ccd667fa57d450b0faf05a'),
                                   vendor_blob(0x183e00, 0x1cac, '252f2ae2c8d73281c6f8d28093675b7e96bc8198ab427c7a0d4f2088bb1d5994'),
                                   vendor_uboot + bytes(-len(vendor_uboot) % 8) + vendor_dtb)
                        if args.stock_hook_probe:
                            def assemble_probe(name, address):
                                obj = Path(directory) / (name + '.o')
                                linked = Path(directory) / (name + '.elf')
                                binary = Path(directory) / (name + '.bin')
                                subprocess.run(['aarch64-linux-gnu-as', '--defsym', f'USE_RK={int(args.stock_hook_rk)}', '-o', str(obj), str(ROOT / 'scripts' / (name + '.S'))], check=True)
                                subprocess.run(['aarch64-linux-gnu-ld', '-Ttext', hex(address),
                                                '--defsym', 'bl31_exit=0x4e8d8', '--defsym', 'bl31_fast=0x4e094',
                                                '--defsym', 'bl31_standard=0x4e09c', '--defsym',
                                                f'rk_log_put={symbols["rk3539_usb_log_put"]}', '-o', str(linked), str(obj)], check=True)
                                subprocess.run(['aarch64-linux-gnu-objcopy', '-O', 'binary', str(linked), str(binary)], check=True)
                                return binary.read_bytes()
                            hook = assemble_probe('rk3539-bl31-hook-probe', 0x52f84)
                            probe = assemble_probe('rk3539-bl31-hook-payload', 0x200000)
                            main = bytearray(regions[0])
                            assert main[0xe090:0xe094] == struct.pack('<I', 0x36f80060)
                            assert len(hook) <= 0x7c and not any(main[0x12f84:0x12f84 + len(hook)])
                            main[0xe090:0xe094] = struct.pack('<I', 0x14000000 | ((0x52f84 - 0x4e090) >> 2))
                            main[0x12f84:0x12f84 + len(hook)] = hook
                            regions = (bytes(main), regions[1], probe.ljust(0x1001, b'\0'))
                    addresses = (0x40000, 0xfaff0000, 0x200000)
                    limits = (0x52000, 0x1d9c, 0x400000)
                    begin = lambda slot, length: struct.pack('<4I', 0x31474b52, 13, length, slot)
                    assert send(cmd_packet(14))[4] == 1
                    assert send(begin(10, 1))[4] == 1
                    assert send(begin(0, 0))[4] == 1
                    for slot, data in enumerate(regions):
                        assert send(begin(slot, limits[slot] + 1))[4] == 1
                        assert send(begin(slot, len(data)))[1] == 6
                        assert send(begin((slot + 1) % 3, 1))[4] == 1
                        assert send(cmd_packet(14))[4] == 1
                        assert send(data_packet(1, b'x'))[4] == 1
                        for offset in range(0, len(data), 496):
                            seq = read(state)
                            bulk_out(data_packet(offset, data[offset:offset + 496]))
                            wait_for(lambda: read(state) != seq, 'stock region packet')
                            assert read(state + 16) == 0, (slot, offset)
                        assert read(state + 4) == 0
                        actual = bytearray()
                        for offset in range(0, len(data), 65536):
                            size = min(65536, len(data) - offset)
                            encoded = qtest(f'read {addresses[slot] + offset:#x} {size:#x}')
                            actual.extend(bytes.fromhex(encoded.removeprefix('0x')))
                        assert actual == data, f'stock region {slot} mismatch'
                        for offset in (0, len(data) - min(64, len(data))):
                            address = addresses[slot] + offset
                            size = min(64, len(data) - offset, 0x10000 - (address & 0xffff))
                            control(((address & 0xffff) << 16) | 0x52c0,
                                    ((size + 1) << 16) | (address >> 16), size + 1, ep_buf + 0x100)
                            assert read_bytes(ep_buf + 0x100, size + 1)[:size + 1] == b'\0' + data[offset:offset + size]
                        assert send(begin(slot, 1))[4] == 1
                        print(f'PASS: stock region {slot} transferred and verified ({len(data)} bytes)', flush=True)
                    print('PASS: invalid, overlapping and out-of-order stock transfers rejected')
                    if args.stock_hook_elf:
                        assert send(begin(8, len(elf_service)))[1] == 6
                        for offset in range(0, len(elf_service), 496):
                            seq = read(state)
                            bulk_out(data_packet(offset, elf_service[offset:offset + 496]))
                            wait_for(lambda: read(state) != seq, 'ELF service packet')
                            assert read(state + 16) == 0
                        encoded = qtest(f'read 0x700000 {len(elf_service):#x}')
                        assert bytes.fromhex(encoded.removeprefix('0x')) == elf_service
                        for offset in range(0, len(elf_service), 128):
                            part = elf_service[offset:offset + 128]
                            address = 0x700000 + offset
                            control(((address & 0xffff) << 16) | 0x52c0,
                                    ((len(part) + 1) << 16) | (address >> 16),
                                    len(part) + 1, ep_buf + 0x100)
                            assert read_bytes(ep_buf + 0x100, len(part) + 1)[:len(part) + 1] == b'\0' + part
                        assert send(begin(8, 1))[4] == 1
                        print('PASS: ELF service segment received over OTG and verified via EP0', flush=True)
                    if args.stock_tee:
                        tee = (vendor_blob(0x185c00, 0x95010, '9f4d218f1695286dbcfd0a1f9e9d588c0954be6d61088609beb2fb9680bd0685')
                               if args.stock_vendor else (ROOT / 'experiments/rk3538/bl32/rk3538_bl32_v1.05.bin').read_bytes())
                        assert send(begin(4, len(tee)))[1] == 6
                        for offset in range(0, len(tee), 496):
                            seq = read(state)
                            bulk_out(data_packet(offset, tee[offset:offset + 496]))
                            wait_for(lambda: read(state) != seq, 'BL32 packet')
                            assert read(state + 16) == 0, offset
                        digest = hashlib.sha256()
                        for offset in range(0, len(tee), 65536):
                            size = min(65536, len(tee) - offset)
                            encoded = qtest(f'read {0x08400000 + offset:#x} {size:#x}')
                            digest.update(bytes.fromhex(encoded.removeprefix('0x')))
                        assert digest.digest() == hashlib.sha256(tee).digest()
                        assert send(struct.pack('<4I', 0x31474b52, 9, 1, 0))[4] == 1
                        print('PASS: vendor BL32 transferred and verified; overlapping Linux slot rejected', flush=True)
                    if args.stock_linux:
                        fit_path = ROOT / 'build/rk3539/linux.itb'
                        if args.stock_retain_linux:
                            tiny = ROOT / 'tiny-core-linux'
                            dt_binary = Path(directory) / 'resident-linux.dtb'
                            dt_source = Path(directory) / 'resident-linux.dts'
                            source_dtb = tiny / 'out/rk3539-desktop/kernel/arch/arm64/boot/dts/rockchip/rk3539-evb1-ddr4-v10.dtb'
                            shutil.copyfile(source_dtb, dt_binary)
                            for node in ('/soc/usb@fc000000', '/soc/sram@fafd0000'):
                                subprocess.run(['fdtput', '-r', str(dt_binary), node], check=True)
                            subprocess.run(['fdtput', '-c', str(dt_binary), '/memory@0'], check=True)
                            subprocess.run(['fdtput', '-t', 's', str(dt_binary), '/memory@0', 'device_type', 'memory'], check=True)
                            subprocess.run(['fdtput', '-t', 'x', str(dt_binary), '/memory@0', 'reg', '0', '0', '0', '40000000'], check=True)
                            for node, status in (('/soc/serial@fdc50000', 'okay'), ('/fiq-debugger', 'disabled')):
                                subprocess.run(['fdtput', '-t', 's', str(dt_binary), node, 'status', status], check=True)
                            subprocess.run(['fdtput', '-c', str(dt_binary), '/reserved-memory/rk-el3-service@700000'], check=True)
                            subprocess.run(['fdtput', '-t', 'x', str(dt_binary), '/reserved-memory/rk-el3-service@700000',
                                            'reg', '0', '700000', '0', '1000'], check=True)
                            subprocess.run(['fdtput', str(dt_binary), '/reserved-memory/rk-el3-service@700000', 'no-map'], check=True)
                            subprocess.run(['dtc', '-I', 'dtb', '-O', 'dts', '-o', str(dt_source), str(dt_binary)], check=True, stderr=subprocess.DEVNULL)
                            source = dt_source.read_text().replace('/dts-v1/;', '/dts-v1/;\n/memreserve/ 0x00700000 0x1000;\n/memreserve/ 0x01020000 0x60000;\n/memreserve/ 0x08400000 0x00e00000;', 1)
                            dt_source.write_text(source)
                            subprocess.run(['dtc', '-I', 'dts', '-O', 'dtb', '-o', str(dt_binary), str(dt_source)], check=True, stderr=subprocess.DEVNULL)
                            if args.stock_full_stick_dtb:
                                subprocess.run(['dtc', '-I', 'dts', '-O', 'dtb', '-o', str(dt_binary),
                                                str(ROOT / 'tv_rk3539_stick_stock.dts')], check=True, stderr=subprocess.DEVNULL)
                                if args.stock_display_bl33:
                                    # The Android stock command line disables fbdev
                                    # and overrides ttyS0 with the FIQ console. U-Boot
                                    # merges it into bootargs instead of replacing it.
                                    subprocess.run(['fdtput', '-t', 's', str(dt_binary), '/chosen',
                                                    'bootargs', ''], check=True)
                                    for node in ('/soc/tve@fdbf0000', '/display-subsystem/route/route-tve'):
                                        subprocess.run(['fdtput', '-t', 's', str(dt_binary), node,
                                                        'status', 'disabled'], check=True)
                                for node, status in (('/soc/serial@fdc50000', 'okay'),
                                                     ('/fiq-debugger', 'disabled')):
                                    subprocess.run(['fdtput', '-t', 's', str(dt_binary), node,
                                                    'status', status], check=True)
                                subprocess.run(['fdtput', '-t', 's', str(dt_binary), '/soc/usb@fc000000',
                                                'status', 'disabled'], check=True)
                                subprocess.run(['fdtput', '-t', 's', str(dt_binary), '/soc/sram@fafd0000',
                                                'status', 'disabled'], check=True)
                                # The vendor decoder parses the SRAM phandle even
                                # when its parent node is disabled, and maps the
                                # firmware's executable SRAM directly.
                                subprocess.run(['fdtput', '-t', 's', str(dt_binary), '/soc/rkvdec@fda10100',
                                                'status', 'disabled'], check=True)
                                # The OTG and host ports share this PHY.  Linux must
                                # not reset or power-manage the resident gadget's PHY.
                                for node in ('/soc/usb2-phy@fdba0000', '/soc/usb@fc100000', '/soc/usb@fc180000'):
                                    subprocess.run(['fdtput', '-t', 's', str(dt_binary), node,
                                                    'status', 'disabled'], check=True)
                                if args.export_ram_bundle or args.stock_display_bl33:
                                    for node in ('/soc/mmc@fdd00000', '/soc/mmc@fdd10000',
                                                 '/soc/mmc@fde00000', '/soc/mmc@fde10000',
                                                 '/soc/spi@fddb0000', '/soc/spi@fde20000',
                                                 '/soc/spi@fdfe0000', '/soc/nand-controller@fde30000'):
                                        subprocess.run(['fdtput', '-t', 's', str(dt_binary), node,
                                                        'status', 'disabled'], check=True)
                                if args.stock_mute_unpack:
                                    subprocess.run(['fdtput', str(dt_binary), '/chosen', 'rk3539-mute-unpack'], check=True)
                                node = '/reserved-memory/qtest-usb@20000000'
                                subprocess.run(['fdtput', '-c', str(dt_binary), node], check=True)
                                subprocess.run(['fdtput', '-t', 'x', str(dt_binary), node,
                                                'reg', '20000000', '100000'], check=True)
                                subprocess.run(['fdtput', str(dt_binary), node, 'no-map'], check=True)
                                if args.stock_no_gpu:
                                    subprocess.run(['fdtput', '-t', 's', str(dt_binary), '/soc/gpu@fb000000',
                                                    'status', 'disabled'], check=True)
                                node = '/reserved-memory/rk-el3-service@700000'
                                subprocess.run(['fdtput', '-c', str(dt_binary), node], check=True)
                                subprocess.run(['fdtput', '-t', 'x', str(dt_binary), node,
                                                'reg', '700000', args.stock_service_reserve_size], check=True)
                                subprocess.run(['fdtput', str(dt_binary), node, 'no-map'], check=True)
                                # The stock ramoops range overlaps the EL3-owned
                                # first 2 MiB and cannot be used by Linux.
                                subprocess.run(['fdtput', '-t', 's', str(dt_binary),
                                                '/reserved-memory/ramoops@110000', 'status', 'disabled'], check=True)
                                for name, address, size in (('rk-el3-low@0', '0', '10f000'),
                                                             ('rk-scmi@10f000', '10f000', '1000'),
                                                             ('rk-el3-low@110000', '110000', 'f0000'),
                                                             ('rk-log@710000', '710000', '2000'),
                                                            ('rk-optee@8400000', '8400000', 'e00000')):
                                    node = '/reserved-memory/' + name
                                    subprocess.run(['fdtput', '-c', str(dt_binary), node], check=True)
                                    subprocess.run(['fdtput', '-t', 'x', str(dt_binary), node,
                                                    'reg', address, size], check=True)
                                    subprocess.run(['fdtput', str(dt_binary), node, 'no-map'], check=True)
                                # Disjoint no-map regions reserve the full 2 MiB
                                # while allowing SCMI to ioremap its shared page.
                                print('Using stick DTS with DWC3 disabled and EL3/OP-TEE memory reserved (U-Boot may apply runtime fixups)', flush=True)
                            init = (tiny / 'initramfs/init').read_text()
                            if args.stock_display_bl33:
                                # This test has no interactive stdin. A shell used as
                                # PID 1 exits on EOF and panics the kernel after X starts.
                                assert init.endswith('exec /bin/sh\n')
                                init = init[:-len('exec /bin/sh\n')] + 'while :; do sleep 60; done\n'
                            marker = 'echo "<3>DESKTOP-OK" > /dev/kmsg'
                            assert init.count(marker) == 1
                            init = init.replace(marker, marker + '\n\t\t(while :; do printf "\\n" > /dev/kmsg; sleep 1; done) &')
                            archive = bytearray()
                            for name, mode, data in (('init', stat.S_IFREG | 0o755, init.encode()), ('TRAILER!!!', 0, b'')):
                                encoded = name.encode() + b'\0'
                                fields = (1, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(encoded), 0)
                                archive.extend(b'070701' + ''.join(f'{v:08x}' for v in fields).encode())
                                archive.extend(encoded); archive.extend(bytes(-len(archive) % 4))
                                archive.extend(data); archive.extend(bytes(-len(archive) % 4))
                            initrd_path = Path(directory) / 'resident-initramfs.gz'
                            initrd = (tiny / 'out/qemu-desktop/initramfs.bin').read_bytes() + gzip.compress(archive, mtime=0)
                            if args.stock_display_bl33:
                                # Four trailing zero bytes are valid initramfs padding and
                                # align the following in-place FIT FDT for arm64 entry.
                                initrd += bytes(4)
                            initrd_path.write_bytes(initrd)
                            fit_path = Path(directory) / 'resident-linux.itb'
                            subprocess.run([sys.executable, str(ROOT / 'scripts/build-rk3539-linux-fit.py'),
                                '--mkimage', str(ROOT / 'experiments/u-boot/tools/mkimage'),
                                '--kernel', str(tiny / 'out/rk3539-desktop/kernel/arch/arm64/boot/Image'),
                                '--initramfs', str(initrd_path), '--dtb', str(dt_binary),
                                '--load-address', '0x02000000', '--output', str(fit_path)], check=True, stdout=subprocess.DEVNULL)
                            if args.stock_display_bl33:
                                fit_data = fit_path.read_bytes()
                                fdt_data = dt_binary.read_bytes()
                                fdt_offset = fit_data.find(fdt_data)
                                if fdt_offset >= 0 and fdt_offset & 7:
                                    initrd_path.write_bytes(initrd + bytes(4))
                                    subprocess.run([sys.executable, str(ROOT / 'scripts/build-rk3539-linux-fit.py'),
                                        '--mkimage', str(ROOT / 'experiments/u-boot/tools/mkimage'),
                                        '--kernel', str(tiny / 'out/rk3539-desktop/kernel/arch/arm64/boot/Image'),
                                        '--initramfs', str(initrd_path), '--dtb', str(dt_binary),
                                        '--load-address', '0x02000000', '--output', str(fit_path)], check=True, stdout=subprocess.DEVNULL)
                                    fit_data = fit_path.read_bytes()
                                    fdt_offset = fit_data.find(fdt_data)
                                assert fdt_offset >= 0 and not (fdt_offset & 7), fdt_offset
                            if args.export_ram_bundle:
                                bundle = args.export_ram_bundle
                                bundle.mkdir(parents=True, exist_ok=False)
                                files = {'bl31.bin': regions[0], 'pmu.bin': regions[1],
                                         'uboot.bin': regions[2], 'service.bin': elf_service,
                                         'optee.bin': tee, 'linux.itb': fit_path.read_bytes()}
                                params = [0] * 64
                                params[0:6] = [0x300103, 0x03d60040, 0x03d600e0, 0x03d60058, 0x03d60088, 0x03d60070]
                                params[6] = params[9] = params[12] = 0x180102
                                params[15:18] = [0x100580101, 0x200000, 0x3c9]
                                params[26:29] = [0x580101, 0x8400000, 0x3c5]
                                files['params.bin'] = struct.pack('<64Q', *params)
                                for name, contents in files.items():
                                    (bundle / name).write_bytes(contents)
                                # A small BusyBox-only diagnostic isolates early initramfs
                                # unpacking from the much larger desktop payload.
                                small_init = (b'#!/bin/busybox sh\n'
                                              b'/bin/busybox mount -t devtmpfs devtmpfs /dev\n'
                                              b'echo "<3>RK3539-SMALL-INIT-OK" > /dev/kmsg\n'
                                              b'while :; do echo "<3>RK3539-SMALL-ALIVE" > /dev/kmsg; /bin/busybox sleep 1; done\n')
                                small_archive = bytearray()
                                for name, mode, data in (('init', stat.S_IFREG | 0o755, small_init), ('TRAILER!!!', 0, b'')):
                                    encoded = name.encode() + b'\0'
                                    fields = (1, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(encoded), 0)
                                    small_archive.extend(b'070701' + ''.join(f'{v:08x}' for v in fields).encode())
                                    small_archive.extend(encoded); small_archive.extend(bytes(-len(small_archive) % 4))
                                    small_archive.extend(data); small_archive.extend(bytes(-len(small_archive) % 4))
                                small_initrd = Path(directory) / 'small-initramfs.gz'
                                small_initrd.write_bytes(gzip.decompress((ROOT / 'experiments/initramfs/initramfs.cpio.gz').read_bytes()) + small_archive)
                                subprocess.run([sys.executable, str(ROOT / 'scripts/build-rk3539-linux-fit.py'),
                                    '--mkimage', str(ROOT / 'experiments/u-boot/tools/mkimage'),
                                    '--kernel', str(args.small_kernel or tiny / 'out/rk3539-desktop/kernel/arch/arm64/boot/Image'),
                                    '--initramfs', str(small_initrd), '--dtb', str(dt_binary),
                                    '--load-address', '0x02000000', '--output', str(bundle / 'small-linux.itb')],
                                    check=True, stdout=subprocess.DEVNULL)
                                micro_obj, micro_elf, micro_bin = (Path(directory) / name for name in ('micro.o', 'micro.elf', 'micro.bin'))
                                subprocess.run(['aarch64-linux-gnu-as', '-o', str(micro_obj), str(ROOT / 'scripts/rk3539-micro-init.S')], check=True)
                                subprocess.run(['aarch64-linux-gnu-ld', '-static', '-o', str(micro_elf), str(micro_obj)], check=True)
                                micro_archive = bytearray()
                                micro_files = [
                                        ('dev', stat.S_IFDIR | 0o755, b'', 0, 0),
                                        ('dev/kmsg', stat.S_IFCHR | 0o600, b'', 1, 11),
                                        ('init', stat.S_IFREG | 0o755, micro_elf.read_bytes(), 0, 0)]
                                if args.micro_padding:
                                    if args.micro_padding_files < 1 or args.micro_padding_files > args.micro_padding:
                                        raise ValueError('micro-padding-files must be between 1 and micro-padding')
                                    for index in range(args.micro_padding_files):
                                        size = args.micro_padding // args.micro_padding_files + (index < args.micro_padding % args.micro_padding_files)
                                        name = 'padding' if args.micro_padding_files == 1 else f'padding{index}'
                                        micro_files.append((name, stat.S_IFREG | 0o644, bytes(size), 0, 0))
                                micro_files.append(('TRAILER!!!', 0, b'', 0, 0))
                                for name, mode, data, rmajor, rminor in micro_files:
                                    encoded = name.encode() + b'\0'
                                    fields = (1, mode, 0, 0, 1, 0, len(data), 0, 0, rmajor, rminor, len(encoded), 0)
                                    micro_archive.extend(b'070701' + ''.join(f'{v:08x}' for v in fields).encode())
                                    micro_archive.extend(encoded); micro_archive.extend(bytes(-len(micro_archive) % 4))
                                    micro_archive.extend(data); micro_archive.extend(bytes(-len(micro_archive) % 4))
                                micro_initrd = Path(directory) / 'micro-initramfs.cpio'
                                micro_initrd.write_bytes(micro_archive)
                                subprocess.run([sys.executable, str(ROOT / 'scripts/build-rk3539-linux-fit.py'),
                                    '--mkimage', str(ROOT / 'experiments/u-boot/tools/mkimage'),
                                    '--kernel', str(args.small_kernel or tiny / 'out/rk3539-desktop/kernel/arch/arm64/boot/Image'),
                                    '--initramfs', str(micro_initrd), '--dtb', str(dt_binary),
                                    '--load-address', '0x02000000', '--output', str(bundle / 'micro-linux.itb')],
                                    check=True, stdout=subprocess.DEVNULL)
                                print(f'Exported experimental RAM bundle to {bundle}; QEMU test still in progress', flush=True)
                                if args.export_before_linux:
                                    return
                        elif args.stock_tee:
                            dt_source = Path(directory) / 'stock-tee.dts'
                            dt_binary = Path(directory) / 'stock-tee.dtb'
                            subprocess.run(['dtc', '-I', 'dtb', '-O', 'dts', '-o', str(dt_source),
                                            str(ROOT / 'build/rk3539/rk3539.dtb')], check=True)
                            source = dt_source.read_text().replace('/dts-v1/;',
                                '/dts-v1/;\n/memreserve/ 0x08400000 0x00e00000;', 1)
                            dt_source.write_text(source)
                            subprocess.run(['dtc', '-I', 'dts', '-O', 'dtb', '-o', str(dt_binary), str(dt_source)], check=True)
                            if args.vendor_autoboot:
                                subprocess.run(['fdtput', '-t', 's', str(dt_binary), '/chosen', 'bootargs',
                                                'console=ttyS0,115200 earlycon rdinit=/stock-init'], check=True)
                            fit_path = Path(directory) / 'stock-tee-linux.itb'
                            if not args.stock_vendor:
                                subprocess.run([sys.executable, str(ROOT / 'scripts/build-rk3539-linux-fit.py'),
                                '--mkimage', str(ROOT / 'experiments/u-boot/tools/mkimage'),
                                '--kernel', str(ROOT / 'linux/linux-7.2.9/arch/arm64/boot/Image'),
                                '--initramfs', str(ROOT / 'experiments/initramfs/initramfs.cpio.gz'),
                                '--dtb', str(dt_binary), '--load-address', '0x02000000', '--output', str(fit_path)],
                                check=True, stdout=subprocess.DEVNULL)
                        if args.stock_vendor:
                            initramfs = (ROOT / 'experiments/initramfs/initramfs.cpio.gz').read_bytes()
                            archive = bytearray()
                            for name, mode, data in (('bin/sh', stat.S_IFLNK | 0o777, b'busybox'),
                                                     ('stock-init', stat.S_IFREG | 0o755, b'#!/bin/sh\nexec /bin/sh\n'),
                                                     ('TRAILER!!!', 0, b'')):
                                encoded = name.encode() + b'\0'
                                fields = (1, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(encoded), 0)
                                archive.extend(b'070701' + ''.join(f'{v:08x}' for v in fields).encode())
                                archive.extend(encoded); archive.extend(bytes(-len(archive) % 4))
                                archive.extend(data); archive.extend(bytes(-len(archive) % 4))
                            initramfs += gzip.compress(archive, mtime=0)
                            if args.vendor_autoboot:
                                assert len(initramfs) == 0x141a19
                            payloads = ((5, 0x04000000, (ROOT / 'linux/linux-7.2.9/arch/arm64/boot/Image').read_bytes()),
                                        (6, 0x07000000, initramfs), (7, 0x03000000, dt_binary.read_bytes()))
                        else:
                            payloads = ((3, 0x10000000, fit_path.read_bytes()),)
                        for slot, address, payload in payloads:
                            assert send(begin(slot, len(payload)))[1] == 6
                            for offset in range(0, len(payload), 496):
                                seq = read(state)
                                bulk_out(data_packet(offset, payload[offset:offset + 496]))
                                wait_for(lambda: read(state) != seq, 'Linux payload packet')
                                assert read(state + 16) == 0, offset
                            digest = hashlib.sha256()
                            for offset in range(0, len(payload), 65536):
                                size = min(65536, len(payload) - offset)
                                encoded = qtest(f'read {address + offset:#x} {size:#x}')
                                digest.update(bytes.fromhex(encoded.removeprefix('0x')))
                            assert digest.digest() == hashlib.sha256(payload).digest()
                            print(f'PASS: Linux slot {slot} downloaded over OTG and verified ({len(payload)} bytes)', flush=True)
                        if args.stock_display_bl33:
                            logo = (args.stock_display_bl33 / 'logo.bmp').read_bytes()
                            assert len(logo) == 691254
                            assert send(begin(9, len(logo)))[1] == 6
                            for offset in range(0, len(logo), 496):
                                seq = read(state)
                                bulk_out(data_packet(offset, logo[offset:offset + 496]))
                                wait_for(lambda: read(state) != seq, 'logo packet')
                                assert read(state + 16) == 0
                            digest = hashlib.sha256()
                            for offset in range(0, len(logo), 65536):
                                size = min(65536, len(logo) - offset)
                                digest.update(bytes.fromhex(qtest(f'read {0x14000000 + offset:#x} {size:#x}').removeprefix('0x')))
                            assert digest.digest() == hashlib.sha256(logo).digest()
                            print('PASS: logo transferred over OTG and verified at 0x14000000', flush=True)
                    if args.stock_boot:
                        wait_for(lambda: read(setup_generation_addr) != setup_generation,
                                 'EP0 retired before BL31 entry')
                        if os.environ.get('RK3539_TRACE_USB'):
                            with socket.socket(socket.AF_UNIX) as sock:
                                sock.connect(str(qmp_path))
                                with sock.makefile('rwb') as qmp:
                                    qmp.readline()
                                    for request in ({'execute': 'qmp_capabilities'},
                                                    {'execute': 'trace-event-set-state', 'arguments': {
                                                        'name': 'usb_xhci_*', 'enable': True}}):
                                        qmp.write((json.dumps(request) + '\n').encode()); qmp.flush()
                                        reply = json.loads(qmp.readline())
                                        assert 'return' in reply, reply
                        if args.stock_sram_check:
                            def dcf_snapshot():
                                return bytes.fromhex(qtest('read 0xfafeb000 0x4310').removeprefix('0x'))
                            before_dcf = dcf_snapshot()
                        bulk_out(struct.pack('<4I', 0x31474b52, 15, 0, 0x51454d55) if args.stock_retain_gadget else cmd_packet(14))
                        if args.stock_bl33_probe:
                            if args.stock_recovery_probe:
                                captured = bytearray()
                                if args.stock_quiet_recovery:
                                    wait_for(lambda: read(0x3de40000) == 0x3539,
                                             'BL33 recovery SMC entry', 90)
                                    if args.stock_recovery_uart_check:
                                        wait_for(lambda: b'EL3-UART-CHECK' in serial.read_bytes(),
                                                 'EL3 recovery UART marker', 90)
                                else:
                                    while b'RK3539-EL3-RECOVERY\n' not in captured:
                                        count = bulk_in(512)
                                        captured.extend(read_bytes(in_dst, count)[:count])
                                assert read(0x3de40000) != 0xdead, 'recovery SMC returned'
                                with socket.socket(socket.AF_UNIX) as sock:
                                    sock.settimeout(30)
                                    sock.connect(str(qmp_path))
                                    with sock.makefile('rwb') as qmp:
                                        qmp.readline()
                                        qmp.write(b'{"execute":"qmp_capabilities"}\n'); qmp.flush()
                                        assert 'return' in json.loads(qmp.readline())
                                        control(0x00005340, 0, 0, 0)
                                        while json.loads(qmp.readline()).get('event') != 'RESET':
                                            pass
                                print('PASS: recovery SMC did not return; EP0 reset reached QEMU', flush=True)
                                return
                            wait_for(lambda: read(0x3de40000) == 0x3539,
                                     'BL33 page probe completion', 90)
                            print('PASS: BL33 page probe wrote observed pages and survived quiet interval', flush=True)
                            return
                        if args.stock_hook_probe or (args.stock_hook_elf and not args.stock_retain_linux):
                            try:
                                wait_for(lambda: read(0x3000018) == 0x1234, 'FuBoot SMC probe', 60)
                            except Exception:
                                print('Probe UART tail:', serial.read_bytes()[-4000:].decode(errors='replace'), flush=True)
                                print('Probe results:', qtest('read 0x3000000 0x20'), flush=True)
                                if args.stock_hook_rk or args.stock_hook_elf:
                                    print('QEMU exception tail:', (Path(directory) / 'stock-tee-qemu.log').read_text(errors='replace')[-6000:], flush=True)
                                raise
                            values = [int.from_bytes(bytes.fromhex(qtest(f'read {0x3000000 + i * 8:#x} 8').removeprefix('0x')), 'little') for i in range(3)]
                            assert values[0] != 0xffffffffffffffff and values[0] == values[2], values
                            assert values[1] == (0 if args.stock_retain_gadget else 0x3539), values
                            output = serial.read_bytes()
                            assert b'OP-TEE' in output and b'No OPTEE provided' not in output
                            print(f'PASS: exact FU_PRINT_CHAR SMC returned {values[1]:#x}; PSCI version before/after {values[0]:#x}; OP-TEE started', flush=True)
                            if args.stock_retain_gadget:
                                count = bulk_in(64)
                                received = read_bytes(in_dst, count)[:count]
                                assert received == b'A', (received, qtest(f'read {trbs + 3 * 16:#x} 16'),
                                                          read(symbols['head']), read(symbols['tail']), read(symbols['inflight']))
                                print('PASS: retained EL3 gadget delivered FuBoot character to USB host', flush=True)
                            return
                        try:
                            if not args.stock_auto_fit:
                                wait_for(lambda: serial.exists() and (b'Run /stock-init as init' if args.vendor_autoboot else b'=> ') in serial.read_bytes(),
                                         'stock U-Boot prompt', 25 if args.stock_tee else 120)
                        except Exception:
                            if args.stock_tee:
                                print('BL32 QEMU diagnostics:', (Path(directory) / 'stock-tee-qemu.log').read_text(errors='replace')[:4000], flush=True)
                                va = 0x0ca20270
                                base = 0x084ca000
                                for shift in (30, 21, 12):
                                    addr = base + ((va >> shift) & 511) * 8
                                    entry = int.from_bytes(bytes.fromhex(qtest(f'read {addr:#x} 8').removeprefix('0x')), 'little')
                                    print(f'BL32 table shift {shift}: {addr:#x} = {entry:#x}', flush=True)
                                    base = entry & 0x0000fffffffff000
                            print('Stock boot UART tail:', serial.read_bytes()[-3000:].decode(errors='replace'), flush=True)
                            raise
                        output = serial.read_bytes() if serial.exists() else b''
                        if args.stock_sram_check:
                            after_dcf = dcf_snapshot()
                            for name, start, end in (('mailbox', 0, 0x800), ('firmware', 0x800, 0x4310)):
                                changed = [i for i in range(start, end) if before_dcf[i] != after_dcf[i]]
                                print(f'DCF {name}: {len(changed)} bytes differ' +
                                      (f', range {0xfafeb000 + changed[0]:#x}..{0xfafeb000 + changed[-1]:#x}' if changed else ''), flush=True)
                            print(f'DCF mailbox first 16 bytes: {after_dcf[:16].hex()}', flush=True)
                            print(f'DCF firmware SHA256: {hashlib.sha256(after_dcf[0x800:]).hexdigest()}', flush=True)
                        if not args.stock_auto_fit:
                            assert b'NOTICE:  BL31:' in output and b'U-Boot ' in output
                        if args.vendor_no_storage:
                            assert b'mmc@fde10000: 0' not in output and b'MMC0:' not in output
                            assert hashlib.sha256(disk.read_bytes()).digest() == disk_digest
                            print('PASS: storage-disabled U-Boot did not bind the emulated eMMC; scratch disk unchanged')
                        if args.stock_tee and not args.stock_auto_fit:
                            assert b'No OPTEE provided' not in output and b'OP-TEE' in output, output[-5000:]
                        if not args.stock_auto_fit:
                            print('PASS: OTG-loaded BL31 entered U-Boot in QEMU')
                        if args.stock_linux:
                            if args.stock_retain_linux:
                                memory_limit = ' mem=1008M' if args.stock_full_stick_dtb else ''
                                if not args.stock_auto_fit:
                                    uart.sendall(('setenv bootargs rdinit=/init maxcpus=1 cpuidle.off=1 clk_ignore_unused earlycon=uart8250,mmio32,0xfdc50000 console=ttyS0,115200 video=HDMI-A-1:3840x2160@30' + memory_limit + '; bootm 0x10000000\n').encode())
                                captured = bytearray()
                                deadline = time.monotonic() + 240
                                try:
                                    while b'DESKTOP-OK' not in captured and time.monotonic() < deadline:
                                        count = bulk_in(512)
                                        captured.extend(read_bytes(in_dst, count)[:count])
                                except Exception:
                                    print('USB console tail:', captured[-3000:].decode(errors='replace'), flush=True)
                                    print('UART tail:', serial.read_bytes()[-3000:].decode(errors='replace'), flush=True)
                                    print('EL3 log state:', *(read(symbols[name]) for name in ('head', 'tail', 'inflight', 'log_busy')), flush=True)
                                    pos = read(symbols['rig_event_pos'])
                                    print('DWC event count/cursor/current:', hex(read(0xfc00c40c)), pos,
                                          hex(read(symbols['events'] + (pos & 63) * 4)), flush=True)
                                    print('DWC IN TRB:', qtest(f'read {trbs + 3 * 16:#x} 16'), flush=True)
                                    print('DWC IN command:', hex(read(0xfc00c83c)), flush=True)
                                    print('xHCI consumer:', event_cursor, 'event ring at consumer:',
                                          qtest(f'read {event + (event_cursor % event_slots) * 16:#x} 16'), flush=True)
                                    if os.environ.get('RK3539_TRACE_USB'):
                                        lines = (Path(directory) / 'stock-tee-qemu.log').read_text(errors='replace').splitlines()
                                        print('USB trace tail:', '\n'.join(line for line in lines if 'usb_xhci_' in line)[-10000:], flush=True)
                                    print('EL3 service now:', qtest('read 0x700000 0x70'), flush=True)
                                    print('QEMU exception tail:', (Path(directory) / 'stock-tee-qemu.log').read_text(errors='replace')[-5000:], flush=True)
                                    raise
                                assert b'DESKTOP-OK' in captured, (captured[-2000:], serial.read_bytes()[-2000:])
                                assert b'Linux version ' in captured
                                if args.expect_usb_uboot:
                                    assert b'U-Boot ' in captured, 'U-Boot banner missing from USB console'
                                    assert captured.index(b'U-Boot ') < captured.index(b'Linux version '), 'U-Boot USB banner arrived after Linux'
                                    print('PASS: U-Boot banner received over USB before Linux', flush=True)
                                if not args.stock_full_stick_dtb:
                                    assert b'console [ttyS0] enabled' in captured
                                assert read(symbols['dropped']) == 0, 'EL3 USB log dropped bytes during boot'
                                print(f'PASS: Linux DESKTOP-OK received over retained FuBoot USB gadget ({len(captured)} bytes)', flush=True)
                                if args.export_smoke_only:
                                    print('DIAGNOSTIC ONLY: display, keepalive and reset checks skipped', flush=True)
                                    return
                                while b'ALIVE xdesktop=' not in captured or b'Xfbdev=1' not in captured:
                                    try:
                                        count = bulk_in(512)
                                    except Exception:
                                        print('Post-desktop USB tail:', captured[-5000:].decode(errors='replace'), flush=True)
                                        print('Post-desktop UART tail:', serial.read_bytes()[-5000:].decode(errors='replace'), flush=True)
                                        print('Post-desktop EL3 queue:', *(read(symbols[name]) for name in ('head', 'tail', 'inflight', 'log_busy', 'dropped')), flush=True)
                                        if args.stock_display_bl33:
                                            with socket.socket(socket.AF_UNIX) as sock:
                                                sock.settimeout(10)
                                                sock.connect(str(qmp_path))
                                                with sock.makefile('rwb') as qmp:
                                                    qmp.readline()
                                                    qmp.write(b'{"execute":"qmp_capabilities"}\n'); qmp.flush()
                                                    assert 'return' in json.loads(qmp.readline())
                                                    path = str(Path(directory) / 'failed-desktop.ppm')
                                                    qmp.write((json.dumps({'execute': 'screendump', 'arguments': {'filename': path, 'device': 'hdmi'}}) + '\n').encode()); qmp.flush()
                                                    print('Post-desktop screenshot reply:', qmp.readline().decode().strip(), flush=True)
                                                    if Path(path).exists():
                                                        image = Path(path).read_bytes()
                                                        print('Post-desktop screenshot bytes:', len(image), 'blue:', image.count(b'\x1e\x6f\xb3'), 'white:', image.count(b'\xff\xff\xff'), flush=True)
                                        raise
                                    captured.extend(read_bytes(in_dst, count)[:count])
                                    alive = re.search(rb'ALIVE xdesktop=(\d+) flwm=(\d+) Xfbdev=(\d+)', captured)
                                    if time.monotonic() >= deadline or (alive and alive.groups() != (b'1', b'1', b'1')):
                                        print('Desktop process timeout USB tail:', captured[-8000:].decode(errors='replace'), flush=True)
                                        print('Desktop process timeout UART tail:', serial.read_bytes()[-8000:].decode(errors='replace'), flush=True)
                                        lines = captured.decode(errors='replace').splitlines()
                                        print('Display-related Linux log:', '\n'.join(line for line in lines if re.search(r'drm|vop|hdmi|framebuffer|fb0|fbcon|memory|iommu', line, re.I)), flush=True)
                                        raise RuntimeError('desktop process confirmation timed out')
                                assert b'ALIVE xdesktop=1 flwm=1 Xfbdev=1' in captured
                                ppm = Path(directory) / 'resident-desktop.ppm'
                                screenshot_deadline = time.monotonic() + 20
                                while True:
                                    with socket.socket(socket.AF_UNIX) as sock:
                                        sock.settimeout(10)
                                        sock.connect(str(qmp_path))
                                        with sock.makefile('rwb') as qmp:
                                            qmp.readline()
                                            for request in ({'execute': 'qmp_capabilities'},
                                                            {'execute': 'screendump', 'arguments': {'filename': str(ppm), 'device': 'hdmi'}}):
                                                qmp.write((json.dumps(request) + '\n').encode()); qmp.flush()
                                                while True:
                                                    reply = json.loads(qmp.readline())
                                                    if 'event' not in reply:
                                                        assert 'return' in reply, reply
                                                        break
                                    with ppm.open('rb') as image_file:
                                        magic = image_file.readline().strip()
                                        width, height = map(int, image_file.readline().split())
                                        depth = image_file.readline().strip()
                                        pixels = image_file.read()
                                    if (magic == b'P6' and depth == b'255' and
                                            pixels.count(b'\x1e\x6f\xb3') > 1000 and
                                            pixels.count(b'\xff\xff\xff') > 10000):
                                        break
                                    if time.monotonic() >= screenshot_deadline:
                                        from collections import Counter
                                        print('Screenshot most common RGB:', Counter(pixels[i:i + 3] for i in range(0, len(pixels), 3)).most_common(8), flush=True)
                                        lines = captured.decode(errors='replace').splitlines()
                                        print('Display-related Linux log:', '\n'.join(line for line in lines if re.search(r'drm|vop|hdmi|framebuffer|fb0|fbcon|ALIVE|LOG /tmp', line, re.I)), flush=True)
                                        raise AssertionError(f'desktop pixels not visible at {width}x{height}')
                                    time.sleep(0.25)
                                print(f'PASS: HDMI screendump {width}x{height} shows desktop background and window', flush=True)
                                tail_start = captured.index(b'DESKTOP-OK')
                                blanks = []
                                while len(blanks) < 40 or blanks[-1] - blanks[0] < 40:
                                    count = bulk_in(512)
                                    captured.extend(read_bytes(in_dst, count)[:count])
                                    blanks = [float(t) for t in re.findall(rb'\[[ \t]*(\d+\.\d+)\][ \t]*\r?\n', captured[tail_start:])]
                                    if time.monotonic() >= deadline:
                                        raise RuntimeError('desktop USB keepalive timed out')
                                assert max(b - a for a, b in zip(blanks, blanks[1:])) < 3
                                assert read(symbols['dropped']) == 0, 'EL3 USB log dropped bytes'
                                print(f'PASS: {len(blanks)} one-second keepalives over {blanks[-1] - blanks[0]:.1f} guest seconds, no drops', flush=True)
                                if args.stock_display_bl33:
                                    storage = ((0xfdd00000, 0xfdd20000), (0xfde00000, 0xfde40000),
                                               (0xfddb0000, 0xfddc0000), (0xfdfe0000, 0xfdff0000))
                                    with (Path(directory) / 'vendor-mmio.trace').open() as trace_file:
                                        for line in trace_file:
                                            match = re.search(r'memory_region_ops_(?:read|write).*addr (0x[0-9a-f]+)', line)
                                            if match:
                                                address = int(match.group(1), 16)
                                                assert not any(start <= address < end for start, end in storage), line
                                    print('PASS: checked storage-controller MMIO quiet in QEMU', flush=True)
                                if args.stock_reset_test:
                                    with socket.socket(socket.AF_UNIX) as sock:
                                        sock.settimeout(30)
                                        sock.connect(str(qmp_path))
                                        with sock.makefile('rwb') as qmp:
                                            qmp.readline()
                                            qmp.write(b'{"execute":"qmp_capabilities"}\n'); qmp.flush()
                                            assert 'return' in json.loads(qmp.readline())
                                            control(0x00005340, 0, 0, 0)
                                            while True:
                                                reply = json.loads(qmp.readline())
                                                if reply.get('event') == 'RESET':
                                                    break
                                    print('PASS: EP0 reset-to-MaskROM request caused QEMU guest reset', flush=True)
                                return
                            command = (f'booti 0x04000000 0x07000000:{len(initramfs):x} 0x03000000' if args.stock_vendor else 'bootm 0x10000000')
                            init_args = 'rdinit=/stock-init' if args.stock_vendor else 'rdinit=/bin/busybox -- sh'
                            if not args.vendor_autoboot:
                                uart.sendall(('setenv bootargs console=ttyS0,115200 earlycon ' + init_args + '; ' + command + '\n').encode())
                            try:
                                wait_for(lambda: (b'Run /stock-init as init' if args.stock_vendor else b'Run /bin/busybox as init') in serial.read_bytes(),
                                         'Linux BusyBox init', 180)
                            except Exception:
                                print('Linux UART tail:', serial.read_bytes()[-5000:].decode(errors='replace'), flush=True)
                                raise
                            uart.sendall(b'echo RK3539_OTG_LINUX_OK\n')
                            try:
                                wait_for(lambda: b'\nRK3539_OTG_LINUX_OK\r\n' in serial.read_bytes(),
                                         'Linux shell response', 30)
                            except Exception:
                                print('Linux shell UART tail:', serial.read_bytes()[-5000:].decode(errors='replace'), flush=True)
                                raise
                            if args.stock_tee:
                                assert b'optee: initialized driver' in serial.read_bytes()
                                print('PASS: Linux OP-TEE driver initialized (synthetic key ladder)')
                            print('PASS: OTG-loaded Linux reached an interactive BusyBox shell in QEMU')
                    return
                if args.ddr_log:
                    log = bytearray()
                    while True:
                        control(0x000057c0, 8 << 16, 8, ep_buf + 0x200)
                        pending, dropped = struct.unpack('<2I', read_bytes(ep_buf + 0x200, 8))
                        if not pending:
                            break
                        n = bulk_in(512)
                        log.extend(read_bytes(in_dst, n)[:n])
                    assert b'DDR ' in log and not dropped, (log, dropped)
                    if not args.no_uart:
                        assert log in serial.read_bytes(), (log, serial.read_bytes())
                    print(f'PASS: mirrored {len(log)} DDR UART bytes to USB, no drops')
                payload = (ROOT / 'futo-bootloader/build/rk3539-tv-stick/qemu-rig/payload.bin').read_bytes()
                assert send(cmd_packet(3, 0x10001))[4] == 1
                assert send(cmd_packet(3, 0))[4] == 1
                for run in range(2):
                    assert send(cmd_packet(3, len(payload)))[1] == 3
                    assert send(cmd_packet(4))[4] == 1
                    assert send(data_packet(0, payload + b'x'))[4] == 1
                    assert send(data_packet(0, payload))[1] == 4
                    assert read_bytes(0x02000000, len(payload))[:len(payload)] == payload
                    if args.el3_hdmi_avi_sched:
                        write(0xfdb00a9c, 0x3000)  # AVI and unrelated DRMI bits set
                    assert send(cmd_packet(4))[1] == 0
                    bulk_in(64)
                    assert read_bytes(in_dst, 22)[:22] == b'Hello world from init\n'
                    # EP0 remains usable after returning to the gadget loop.
                    control(0x100052c0, (17 << 16) | 0xfafd, 17, ep_buf + 0x100)
                    assert read_bytes(ep_buf + 0x100, 17)[:17] == b'\0' + ddr[:16]
                if not args.no_uart:
                    assert serial.read_bytes().count(b'Hello world from init\n') == 2
                print('PASS: EL3 direct-call init returned to SRAM gadget and ran again on the same USB session')
                if not args.no_uart:
                    print('PASS: FuBoot print retained UART output')
                echo = (ROOT / 'futo-bootloader/build/rk3539-tv-stick/qemu-rig/echo.bin').read_bytes()
                for byte in (b'Q', b'Z'):
                    assert send(cmd_packet(3, len(echo)))[1] == 3
                    assert send(data_packet(0, echo))[1] == 4
                    before = state_words()[0]
                    # EL2's temporary service only handles bulk events; wait
                    # until the final status control transfer is fully retired.
                    wait_for(lambda: read(setup_generation_addr) != setup_generation,
                             'EP0 retired before EL2 entry')
                    bulk_out(cmd_packet(6))
                    bulk_out(byte)
                    bulk_in(64)
                    assert read_bytes(in_dst, 1)[:1] == byte
                    wait_for(lambda: state_words()[0] != before, 'EL2 console return')
                    assert state_words()[1] == 0
                print('PASS: EL2 echoed two host bytes through EL3 on the same USB session')
                if args.el2_hello:
                    for name in ('return', 'fault', 'el2-fault'):
                        probe = (ROOT / f'futo-bootloader/build/rk3539-tv-stick/qemu-rig/{name}.bin').read_bytes()
                        assert send(cmd_packet(3, len(probe)))[1] == 3
                        for offset in range(0, len(probe), 496):
                            assert send(data_packet(offset, probe[offset:offset + 496]))[4] == 0
                        wait_for(lambda: read(setup_generation_addr) != setup_generation,
                                 'EP0 retired before diagnostic probe')
                        bulk_out(cmd_packet(6))
                        wait_for(lambda: read(state + 4) == 0, 'diagnostic return')
                        control(0x000057c0, 48 << 16, 48, ep_buf + 0x100)
                        diag = struct.unpack('<6Q', read_bytes(ep_buf + 0x100, 48)[:48])
                        if name in ('return', 'el2-fault'):
                            assert diag[0:2] == (2, 8) and diag[2] >> 26 == 0x17 and diag[5] & 15 == 9, diag
                        else:
                            assert diag[0:2] == (2, 4) and diag[2] >> 26 == 0, diag
                        print(f'PASS: {name} diagnostic via EP0: {diag}')
                        control(0x000058c0, 88 << 16, 88, ep_buf + 0x100)
                        detail = struct.unpack('<11Q', read_bytes(ep_buf + 0x100, 88)[:88])
                        assert detail[0] & 0x501 == 0x501 and detail[1:6] == (
                            0x80000000, 0x30c51c30, 0x02000000, 0x3c9, 0x02100000), detail
                        if name == 'el2-fault':
                            assert detail[6] == 5 and detail[7] >> 26 == 0, detail
                        elif name == 'return':
                            assert detail[6] == 0, detail
                        print(f'PASS: {name} handoff and EL2 detail: {detail}')
                    hello = (ROOT / 'futo-bootloader/build/rk3539-tv-stick/qemu-rig/el2-hello.bin').read_bytes()
                    expected = b'Hello world from EL2\n'
                    for run in range(2):
                        assert send(cmd_packet(3, len(hello)))[1] == 3
                        assert send(data_packet(0, hello))[1] == 4
                        assert read_bytes(0x02000000, len(hello))[:len(hello)] == hello
                        control(0x000052c0, ((len(hello) + 1) << 16) | 0x0200,
                                len(hello) + 1, ep_buf + 0x100)
                        assert read_bytes(ep_buf + 0x100, len(hello) + 1)[:len(hello) + 1] == b'\0' + hello
                        wait_for(lambda: read(setup_generation_addr) != setup_generation,
                                 'EP0 retired before EL2 greeting')
                        bulk_out(cmd_packet(6))
                        text = bytearray()
                        while len(text) < len(expected):
                            n = bulk_in(64)
                            text.extend(read_bytes(in_dst, n)[:n])
                        assert text == expected, text
                        assert state_words()[1] == 0, 'EL2 did not return to gadget loop'
                    print('PASS: EL2 greeting and return to gadget loop twice on one USB session')
                if args.el2_hdmi or args.el3_hdmi:
                    level = 'el3' if args.el3_hdmi else 'el2'
                    suffix = '-vop-mixer' if args.el3_hdmi_vop_mixer else '-vop-scale' if args.el3_hdmi_vop_scale else '-qp-port' if args.el3_hdmi_qp_port else '-inno-port' if args.el3_hdmi_inno_port else '-i2s-select' if args.el3_hdmi_i2s_select else '-compare' if args.el3_hdmi_compare else '-vop-first' if args.el3_hdmi_vop_first else '-reg-snapshot' if args.el3_hdmi_reg_snapshot else '-fb-crc' if args.el3_hdmi_fb_crc else '-stock-firewall' if args.el3_hdmi_stock_firewall else '-stock-fb' if args.el3_hdmi_stock_fb else '-dither' if args.el3_hdmi_dither else '-phy-cycle' if args.el3_hdmi_phy_cycle else '-avi-sched' if args.el3_hdmi_avi_sched else '-early-avi' if args.el3_hdmi_early_avi else '-stock-avi' if args.el3_hdmi_stock_avi else '-late-driver' if args.el3_hdmi_late_driver else '-crc' if args.el3_hdmi_crc else '-late-avi' if args.el3_hdmi_late_avi else '-no-avmute' if args.el3_hdmi_no_avmute else '-clock' if args.el3_hdmi_clock else '-pre-tmds' if args.el3_hdmi_pre_tmds else '-phy' if args.el3_hdmi_phy else '-edid' if args.el3_hdmi_edid else '-hpd' if args.el3_hdmi_hpd else '-quiet' if args.el3_hdmi_quiet else '-sgrf' if args.el3_hdmi_sgrf else '-solid' if args.el3_hdmi_solid else ''
                    if args.el3_hdmi_phy_snapshot:
                        suffix = '-phy-snapshot'
                    if args.el3_hdmi_qp_hdcp:
                        suffix = '-qp-hdcp'
                    payload = (ROOT / f'build/rk3539/hdmi-demo/rk3539-hdmi-{level}{suffix}.bin').read_bytes()
                    assert send(cmd_packet(3, len(payload)))[1] == 3
                    for offset in range(0, len(payload), 496):
                        assert send(data_packet(offset, payload[offset:offset + 496]))[4] == 0
                    assert read_bytes(0x02000000, len(payload))[:len(payload)] == payload
                    wait_for(lambda: read(setup_generation_addr) != setup_generation,
                             'EP0 retired before HDMI EL2 entry')
                    bulk_out(cmd_packet(4 if args.el3_hdmi else 6))
                    text = bytearray()
                    while not args.el3_hdmi_quiet and f'HDMI {level.upper()} returning to gadget\n'.encode() not in text:
                        n = bulk_in(512)
                        text.extend(read_bytes(in_dst, n)[:n])
                        assert len(text) < 8192, text
                    print(text.decode(errors='replace'), flush=True)
                    if not args.el3_hdmi_quiet:
                        assert b'HDMI result=0x00000000' in text, text
                    if args.el3_hdmi_sgrf:
                        assert b'SGRF 00c after=0x00020002' in text, text
                        assert b'GRF 008 after=0x00f00070' in text, text
                    if args.el3_hdmi_solid and not args.el3_hdmi_quiet:
                        assert b'ESmart control=0x00000000' in text, text
                        assert b'VP0 background=0x000ff000' in text, text
                    wait_for(lambda: state_words()[1] == 0, 'HDMI EL2 return')
                    if args.el3_hdmi:
                        record = struct.unpack('<7I', read_bytes(0x03000000, 28)[:28])
                        if args.el3_hdmi_edid:
                            # Read the exported base at offset 0x100 via EP0.
                            control((0x100 << 16) | 0x52c0, (129 << 16) | 0x0300, 129, ep_buf + 0x100)
                            exported = read_bytes(ep_buf + 0x100, 129)[:129]
                            assert exported[:9] == b'\0\x00\xff\xff\xff\xff\xff\xff\x00' and sum(exported[1:]) % 256 == 0, exported
                            print('PASS: validated EDID base exported through gadget EP0', flush=True)
                        assert record[0] == 0x524b4844 and record[2] & 0xff == 0xff, record
                        if not (args.el3_hdmi_clock or args.el3_hdmi_no_avmute or args.el3_hdmi_late_avi or args.el3_hdmi_crc or args.el3_hdmi_late_driver or args.el3_hdmi_stock_avi or args.el3_hdmi_early_avi or args.el3_hdmi_avi_sched or args.el3_hdmi_phy_cycle or args.el3_hdmi_dither or args.el3_hdmi_stock_fb):
                            assert record[5] != record[6], record
                        control(0x000052c0, (29 << 16) | 0x0300, 29, ep_buf + 0x100)
                        assert read_bytes(ep_buf + 0x100, 29)[:29] == b'\0' + struct.pack('<7I', *record)
                        print(f'PASS: HDMI RAM checkpoints available via gadget EP0: {record}', flush=True)
                        if args.el3_hdmi_quiet:
                            result = struct.unpack('<16I', read_bytes(0x03000000, 64)[:64])
                            assert result[7] == 0 and result[8] & 8, result
                            if args.el3_hdmi_clock or args.el3_hdmi_no_avmute or args.el3_hdmi_late_avi or args.el3_hdmi_crc or args.el3_hdmi_late_driver or args.el3_hdmi_stock_avi or args.el3_hdmi_early_avi or args.el3_hdmi_avi_sched or args.el3_hdmi_phy_cycle or args.el3_hdmi_dither or args.el3_hdmi_stock_fb:
                                if args.el3_hdmi_phy_snapshot:
                                    assert result[9] & 4 and result[14] & 0xf == 0xf, result
                                elif not args.el3_hdmi_reg_snapshot:
                                    assert result[9] and result[12] and result[11] <= 3 and result[14] <= 3, result
                                else:
                                    assert result[9] == 0x80100033, result
                                if args.el3_hdmi_crc:
                                    assert result[1] == 0x000ff000, result
                                if args.el3_hdmi_stock_avi or args.el3_hdmi_early_avi or args.el3_hdmi_avi_sched or args.el3_hdmi_phy_cycle or args.el3_hdmi_dither or args.el3_hdmi_stock_fb:
                                    assert result[2] & (1 << 16) and result[4] & 0x2008 == 0x2008, result
                                    assert read(0xfdb00be4) == 0x00281027
                                if args.el3_hdmi_dither:
                                    assert read(0xfdbe0c00) & 0x60000 == 0x60000
                                if args.el3_hdmi_stock_fb:
                                    if not args.el3_hdmi_fb_crc:
                                        assert result[3] == 0x00400001 and result[6] & 0x60000 == 0x60000, result
                                    fb = 0x10000000 if args.el3_hdmi_stock_firewall else 0x08000000
                                    assert read(0xfdbe1814) == fb
                                    assert read(fb) == (0xff00ff00 if args.el3_hdmi_fb_crc else 0xffffffff)
                                    ppm = Path(directory) / 'stock-fb.ppm'
                                    with socket.socket(socket.AF_UNIX) as sock:
                                        sock.settimeout(5)
                                        sock.connect(str(qmp_path))
                                        with sock.makefile('rwb') as qmp:
                                            qmp.readline()
                                            def request(cmd):
                                                qmp.write((json.dumps(cmd) + '\n').encode())
                                                qmp.flush()
                                                while True:
                                                    reply = json.loads(qmp.readline())
                                                    if 'event' not in reply:
                                                        assert 'return' in reply, reply
                                                        return
                                            request({'execute': 'qmp_capabilities'})
                                            for _ in range(50):
                                                request({'execute': 'screendump', 'arguments': {'filename': str(ppm), 'device': 'hdmi'}})
                                                with ppm.open('rb') as f:
                                                    header = [f.readline().strip() for _ in range(3)]
                                                    pixels = f.read()
                                                if header == [b'P6', b'1920 1080', b'255']:
                                                    break
                                                time.sleep(0.1)
                                    assert header == [b'P6', b'1920 1080', b'255'], header
                                    expected = ((b'\x00\xff\x00',) * 8 if args.el3_hdmi_fb_crc else (b'\xff\xff\xff', b'\xff\xff\x00', b'\x00\xff\xff', b'\x00\xff\x00', b'\xff\x00\xff', b'\xff\x00\x00', b'\x00\x00\xff', b'\x00\x00\x00'))
                                    assert tuple(pixels[(i * 240 + 120) * 3:(i * 240 + 120) * 3 + 3] for i in range(8)) == expected
                                    print('PASS: QEMU HDMI framebuffer output matches expected colors', flush=True)
                                if args.el3_hdmi_avi_sched:
                                    assert read(0xfdb00a9c) == 0x2000
                            elif args.el3_hdmi_phy:
                                assert result[9] & 1 and result[10:] == (0,) * 6, result
                            elif args.el3_hdmi_hpd or args.el3_hdmi_edid or args.el3_hdmi_pre_tmds:
                                assert result[9:] == (0,) * 7, result
                            else:
                                assert not (result[14] & 1) and result[15] == 0x000ff000, result
                            print(f'PASS: quiet HDMI result record: {result}', flush=True)
                    assert send(cmd_packet(10))[4] == 1, 'gadget did not process a subsequent command'
                    print(f'PASS: HDMI {level.upper()} diagnostic returned to working gadget loop', flush=True)
                    if args.el3_hdmi_compare:
                        count = read(0x03000400)
                        assert count == 37, count
                        pairs = [(read(0x03000404 + i * 8), read(0x03000408 + i * 8)) for i in range(count)]
                        assert pairs[0][0] == 0xfdbe0304 and pairs[-1][0] == 0xfdb802bc, pairs
                        assert dict(pairs)[0xfdb00aa8] == 0x2008, pairs
                        captured = bytearray()
                        for off in range(0, 4 + count * 8, 128):
                            size = min(128, 4 + count * 8 - off)
                            control(((0x400 + off) << 16) | 0x52c0,
                                    ((size + 1) << 16) | 0x0300, size + 1, ep_buf + 0x100)
                            response = bytes.fromhex(qtest(f'read {ep_buf + 0x100:#x} {size + 1:#x}').removeprefix('0x'))
                            assert len(response) == size + 1 and response[0] == 0, response
                            captured.extend(response[1:])
                        assert struct.unpack_from('<I', captured)[0] == count
                        assert list(struct.iter_unpack('<II', captured[4:])) == pairs
                        print('PASS: matched HDMI register snapshot available in RAM', flush=True)
                    if args.el3_hdmi_vop_scale:
                        assert read(0xfdbe181c) == 640
                        assert read(0xfdbe1820) == (359 << 16) | 639
                        assert read(0xfdbe1824) == (1079 << 16) | 1919
                        assert read(0xfdbe1830) == 0x59
                        x = (639 << 16) // 1919
                        y = (359 << 16) // 1079
                        assert read(0xfdbe1834) == (y << 16) | x
                        print('PASS: source-derived ESmart 640x360 scaling configured', flush=True)
                    if args.el3_hdmi_vop_mixer:
                        for off in (0x620, 0x630, 0x640, 0x650, 0x680):
                            assert tuple(read(0xfdbe0000 + off + i * 4) for i in range(4)) == (0xff01a0, 0xff0060, 0x20, 0x74)
                        for off in (0x6a0, 0x6b0):
                            assert tuple(read(0xfdbe0000 + off + i * 4) for i in range(4)) == (0xff01a0, 0xff0060, 0x20, 0x70)
                        print('PASS: source-derived VOP mixer registers configured', flush=True)
                    if args.el3_hdmi_vop_first:
                        mmio = (Path(directory) / 'vendor-mmio.trace').read_text(errors='replace')
                        writes = [line for line in mmio.splitlines() if 'memory_region_ops_write' in line]
                        if args.el3_hdmi_qp_hdcp:
                            for addr, bits in ((0xfdb008e0, 1), (0xfdb00864, 0x200)):
                                values = [int(m.group(1), 16) for line in writes
                                          if (m := re.search(rf'addr {addr:#x} value (0x[0-9a-f]+)', line))]
                                assert any(value & bits == bits for value in values), f'HDCP diagnostic write missing at {addr:#x}'
                            print('PASS: both requested rk QP HDCP accesses executed', flush=True)
                        if args.rk_display_trace_output:
                            entries = []
                            for line in writes:
                                match = re.search(r'addr (0x[0-9a-f]+) value (0x[0-9a-f]+)', line)
                                if not match:
                                    continue
                                addr, value = (int(v, 16) for v in match.groups())
                                if ((0xfdbe0000 <= addr < 0xfdbf0000) or
                                    (0xfdb00000 <= addr < 0xfdb20000) or
                                    (0xfdb80000 <= addr < 0xfdb81000)):
                                    entries.append((addr, value))
                            assert entries
                            args.rk_display_trace_output.write_text(''.join(f'{addr:08x} {value:08x}\n' for addr, value in entries))
                            print(f'PASS: captured {len(entries)} rk display MMIO writes', flush=True)
                        if args.el3_hdmi_i2s_select:
                            assert any('addr 0xfd17006c value 0x10001 ' in line for line in writes), 'I2S select write absent'
                            print('PASS: vendor I2S select bit written', flush=True)
                        vop = next(i for i, line in enumerate(writes) if 'addr 0xfdbe0304 ' in line)
                        tx = next(i for i, line in enumerate(writes) if 'addr 0xfdb00968 ' in line)
                        assert vop < tx, 'VOP route must be programmed before TX link'
                        storage = ((0xfdd00000, 0xfdd20000), (0xfde00000, 0xfde40000))
                        for line in mmio.splitlines():
                            match = re.search(r'memory_region_ops_(?:read|write).*addr (0x[0-9a-f]+)', line)
                            if match:
                                address = int(match.group(1), 16)
                                assert not any(start <= address < end for start, end in storage), line
                        print('PASS: VOP route precedes TX link; checked storage MMIO quiet', flush=True)
                        with socket.socket(socket.AF_UNIX) as sock:
                            sock.settimeout(10)
                            sock.connect(str(qmp_path))
                            with sock.makefile('rwb') as qmp:
                                qmp.readline()
                                qmp.write(b'{"execute":"qmp_capabilities"}\n')
                                qmp.flush()
                                assert 'return' in json.loads(qmp.readline())
                                control(0x00005340, 0, 0, 0)
                                while json.loads(qmp.readline()).get('event') != 'RESET':
                                    pass
                        print('PASS: HDMI variant host recovery reset', flush=True)
                if args.linux_bootstrap:
                    shim = (ROOT / 'tiny-core-linux/out/rk3539-tiny/linux-shim.bin').read_bytes()
                    if args.usb_linux:
                        # Slot IDs choose firmware-enforced, nonoverlapping windows.
                        assert send(struct.pack('<4I', 0x31474b52, 9, 1, 3))[4] == 1
                        assert send(struct.pack('<4I', 0x31474b52, 9, 0, 0))[4] == 1
                        assert send(struct.pack('<4I', 0x31474b52, 9, 0x03000001, 0))[4] == 1
                        assert send(cmd_packet(10))[4] == 1
                        for slot, path in enumerate((image, initrd, dtb_path)):
                            data = path.read_bytes()
                            reply = send(struct.pack('<4I', 0x31474b52, 9, len(data), slot))
                            assert reply[1] == 5 and reply[4] == 0, reply
                            assert send(cmd_packet(10))[4] == 1
                            assert send(data_packet(1, b'x'))[4] == 1
                            for offset in range(0, len(data), 496):
                                seq = read(state)
                                bulk_out(data_packet(offset, data[offset:offset + 496]))
                                wait_for(lambda: read(state) != seq, 'Linux bulk packet')
                                if read(state + 16):
                                    raise RuntimeError(f'Linux slot {slot} rejected offset {offset:#x}')
                            assert read(state + 4) == 0
                            address = (0x08000000, 0x0b000000, 0x0c000000)[slot]
                            digest = hashlib.sha256()
                            for offset in range(0, len(data), 65536):
                                size = min(65536, len(data) - offset)
                                encoded = qtest(f'read {address + offset:#x} {size:#x}')
                                digest.update(bytes.fromhex(encoded.removeprefix('0x')))
                            assert digest.digest() == hashlib.sha256(data).digest(), f'slot {slot} readback mismatch'
                            print(f'PASS: USB downloaded and verified slot {slot}: {len(data)} bytes', flush=True)
                    assert send(cmd_packet(3, len(shim)))[1] == 3
                    assert send(data_packet(0, shim))[1] == 4
                    if args.kernel_usb_log:
                        wait_for(lambda: read(setup_generation_addr) != setup_generation,
                                 'EP0 retired before Linux entry')
                    bulk_out(cmd_packet(10 if args.usb_linux else 7))
                    if args.kernel_usb_log:
                        output = bytearray()
                        desktop_time = None
                        while True:
                            try:
                                n = bulk_in(512)
                            except RuntimeError as e:
                                names = ('rig_event_pos', 'log_busy', 'log_result', 'head', 'tail', 'inflight', 'dropped')
                                debug = {name: hex(read(symbols[name])) for name in names if name in symbols}
                                pos = read(symbols['rig_event_pos'])
                                debug['event_count'] = hex(read(0xfc00c40c))
                                debug['host_event_cursor'] = event_cursor
                                debug['next_event'] = hex(read(symbols['events'] + (pos & 63) * 4))
                                debug['queued'] = read_bytes(symbols['log_buffer'] + read(symbols['tail']), min(512, read(symbols['head']) - read(symbols['tail'])))
                                if serial.exists():
                                    debug['uart_tail'] = serial.read_bytes()[-1500:]
                                with socket.socket(socket.AF_UNIX) as sock:
                                    sock.settimeout(5)
                                    sock.connect(str(qmp_path))
                                    with sock.makefile('rwb') as qmp:
                                        qmp.readline()
                                        for request in ({'execute': 'qmp_capabilities'},
                                                        {'execute': 'human-monitor-command', 'arguments': {'command-line': 'info registers'}}):
                                            qmp.write((json.dumps(request) + '\n').encode()); qmp.flush()
                                            reply = json.loads(qmp.readline())
                                        debug['cpu'] = reply.get('return', '')[:1000]
                                        request = {'execute': 'screendump', 'arguments': {'filename': str(Path(directory) / 'failure.ppm'), 'device': 'hdmi'}}
                                        qmp.write((json.dumps(request) + '\n').encode()); qmp.flush()
                                        debug['screendump'] = json.loads(qmp.readline())
                                        ppm = Path(directory) / 'failure.ppm'
                                        if ppm.exists():
                                            pixels = ppm.read_bytes()
                                            debug['white_pixels'] = pixels.count(b'\xff\xff\xff')
                                raise RuntimeError(f'{e}; USB state: {debug}; USB log tail: {output[-1200:]!r}') from e
                            output.extend(read_bytes(in_dst, n)[:n])
                            if len(output) > 262144:
                                raise RuntimeError(f'normal console marker missing from USB log: {output[-256:]!r}')
                            if args.usb_keepalive:
                                if desktop_time is None and b'DESKTOP-OK' in output:
                                    desktop_time = time.monotonic()
                                if desktop_time is not None and time.monotonic() - desktop_time >= 60:
                                    break
                            elif (b'bootconsole [uart8250] disabled' in output and
                                  len(output) >= output.find(b'bootconsole [uart8250] disabled') + 140):
                                break
                        assert b'Linux version ' in output, 'missing early kernel banner'
                        assert b'console [ttyS0] enabled' in output, 'missing normal console registration'
                        print('PASS: early and normal kernel console markers over EL3 USB')
                        print('USB kernel log excerpt:', output[:500].decode(errors='replace').strip())
                        if args.usb_keepalive:
                            tail = output[output.index(b'DESKTOP-OK'):]
                            blanks = [float(t) for t in re.findall(rb'\[[ \t]*(\d+\.\d+)\][ \t]*\r?\n', tail)]
                            assert len(blanks) >= 40, f'only {len(blanks)} blank printk lines after desktop'
                            assert blanks[-1] - blanks[0] >= 40, f'blank lines cover only {blanks[-1] - blanks[0]:.1f} guest seconds'
                            gaps = [b - a for a, b in zip(blanks, blanks[1:])]
                            assert max(gaps) < 3, f'blank printk gap {max(gaps):.1f} guest seconds'
                            assert read(symbols['dropped']) == 0, 'EL3 USB queue dropped bytes'
                            print(f'PASS: {len(blanks)} blank printk lines over {blanks[-1] - blanks[0]:.1f} guest seconds after DESKTOP-OK; no queue drops')
                            ppm = Path(directory) / 'usb-desktop.ppm'
                            with socket.socket(socket.AF_UNIX) as sock:
                                sock.settimeout(5)
                                sock.connect(str(qmp_path))
                                with sock.makefile('rwb') as qmp:
                                    qmp.readline()
                                    for request in ({'execute': 'qmp_capabilities'},
                                                    {'execute': 'screendump', 'arguments': {'filename': str(ppm), 'device': 'hdmi'}}):
                                        qmp.write((json.dumps(request) + '\n').encode()); qmp.flush()
                                        while True:
                                            reply = json.loads(qmp.readline())
                                            if 'event' not in reply:
                                                if 'return' not in reply:
                                                    raise RuntimeError(reply)
                                                break
                            with ppm.open('rb') as f:
                                magic = f.readline().strip()
                                width, height = map(int, f.readline().split())
                                depth = f.readline().strip()
                                pixels = f.read()
                            interior = b''.join(pixels[(y * width + 140) * 3:(y * width + min(width, 580)) * 3]
                                                for y in range(140, min(height, 260))) if width > 140 else b''
                            assert (magic == b'P6' and depth == b'255' and
                                    (not args.desktop_4k or (width, height) == (3840, 2160)) and
                                    pixels.count(b'\x1e\x6f\xb3') > 1000 and
                                    pixels.count(b'\xff\xff\xff') > 10000 and
                                    b'\xff\xff\xff' * 150 in pixels and
                                    interior.count(b'\x00\x00\x00') > 100), 'desktop screenshot check failed'
                            print(f'PASS: HDMI screenshot {width}x{height} contains the X demo window after logging')
                        return
                    if args.desktop:
                        ppm = (args.linux_trace.resolve().with_suffix('.ppm') if args.linux_trace
                               else Path(directory) / 'hdmi.ppm')
                        def desktop_visible():
                            with socket.socket(socket.AF_UNIX) as sock:
                                sock.settimeout(5)
                                sock.connect(str(qmp_path))
                                with sock.makefile('rwb') as qmp:
                                    json.loads(qmp.readline())
                                    for request in ({'execute': 'qmp_capabilities'},
                                                    {'execute': 'screendump', 'arguments': {'filename': str(ppm), 'device': 'hdmi'}}):
                                        qmp.write((json.dumps(request) + '\n').encode()); qmp.flush()
                                        while True:
                                            reply = json.loads(qmp.readline())
                                            if 'event' not in reply:
                                                if 'return' not in reply: raise RuntimeError(reply)
                                                break
                            with ppm.open('rb') as f:
                                magic, dimensions, depth = (f.readline().strip() for _ in range(3))
                                pixels = f.read()
                            width, height = map(int, dimensions.split())
                            interior = b''.join(pixels[(y * width + 140) * 3:(y * width + min(width, 580)) * 3]
                                                for y in range(140, min(height, 260))) if width > 140 else b''
                            return (magic == b'P6' and depth == b'255' and
                                    (not args.desktop_4k or (width, height) == (3840, 2160)) and
                                    pixels.count(b'\x1e\x6f\xb3') > 1000 and
                                    pixels.count(b'\xff\xff\xff') > 10000 and
                                    b'\xff\xff\xff' * 150 in pixels and
                                    interior.count(b'\x00\x00\x00') > 100)
                        wait_for(desktop_visible, 'HDMI desktop screenshot', 180)
                        with ppm.open('rb') as f:
                            f.readline()
                            width, height = map(int, f.readline().split())
                        print(f'PASS: RK3539 HDMI screenshot {width}x{height} contains Tiny Core X demo window and text')
                        return
                    symbols_out = subprocess.check_output([nm, str(ROOT / 'tiny-core-linux/out/rk3539-tiny/kernel/vmlinux')], text=True)
                    funcs = {parts[2]: int(parts[0], 16) for line in symbols_out.splitlines()
                             if len(parts := line.split()) == 3 and parts[2] in ('start_kernel', 'run_init_process')}
                    assert len(funcs) == 2, funcs
                    elf_header = subprocess.check_output(['aarch64-linux-gnu-readelf', '-h',
                        str(ROOT / 'experiments/initramfs/rootfs/bin/busybox')], text=True)
                    match = re.search(r'Entry point address:\s*(0x[0-9a-fA-F]+)', elf_header)
                    assert match
                    funcs['busybox_entry'] = int(match.group(1), 16)
                    found = set()
                    def scan():
                        if linux_trace.exists():
                            data = linux_trace.read_text(errors='replace').lower()
                            for match in re.finditer(r'0x([0-9a-f]+):[^\n]*\n((?:objd-t: [0-9a-f]+\n)+)', data):
                                start = int(match.group(1), 16)
                                size = sum(len(x) // 2 for x in re.findall(r'objd-t: ([0-9a-f]+)', match.group(2)))
                                for name, addr in funcs.items():
                                    if start <= addr < start + size:
                                        found.add(name)
                        return len(found) == len(funcs)
                    wait_for(scan, f'Linux init checkpoints; expected {funcs}', 60)
                    print('PASS: rk entered preloaded Linux; kernel init and BusyBox entry executed')
                return

            if board:
                print('PASS: rk ' + ('pre-DDR SRAM first stage' if args.first_stage else 'board DDR startup') + ' and OTG enumeration (QEMU)')
                def memory_read(address, length):
                    n = length + 1
                    control(((address & 0xffff) << 16) | 0x52c0,
                            (n << 16) | (address >> 16), n, ep_buf + 0x100)
                    return read_bytes(ep_buf + 0x100, n)[:n]

                address = 0x09001000
                pattern = bytes((i * 17 + 3) & 255 for i in range(255))
                write_bytes(address, pattern)
                assert memory_read(address, 255) == ((b'\1' + bytes(255)) if args.first_stage else (b'\0' + pattern))
                assert memory_read(0xfafd1000, 16) == b'\0' + read_bytes(0xfafd1000, 16)
                assert memory_read(0xffff0000, 16) == b'\0' + read_bytes(0xffff0000, 16)
                if args.first_stage:
                    candidate = memory_read(0xfffd0000, 16)
                    assert candidate[0] in (0, 1), candidate.hex()
                    assert memory_read(0xfffcffff, 2) == b'\1' + bytes(2)
                    assert memory_read(0xfffd000f, 2) == b'\1' + bytes(2)
                assert memory_read(0xfc000000, 4) == b'\1' + bytes(4)
                write_bytes(0xfafef000, b'upper-sram')
                assert memory_read(0xfafef000, 10) == b'\0upper-sram'
                result = memory_read(0xfafeffff, 2)
                assert result == b'\1' + bytes(2), (result.hex(), hex(read(setup_addr)), hex(read(setup_addr + 4)), hex(read(symbols['read_reply'])))
                assert memory_read(0xfffffffe, 4) == b'\1' + bytes(4)
                assert memory_read(address + 3, 7) == ((b'\1' + bytes(7)) if args.first_stage else (b'\0' + pattern[3:10]))
                print('PASS: EP0 SRAM/ROM reads, DRAM ' + ('rejection' if args.first_stage else 'reads') + ', bounds and recovery')
                def fault_info():
                    control(0x000054c0, 24 << 16, 24, ep_buf + 0x200)
                    return struct.unpack('<3Q', read_bytes(ep_buf + 0x200, 24))

                assert fault_info() == (0, 0, 0)
                # Exercise the wire format using injected state, not a real abort.
                fake = (1, 0x96000010, 0xffff2308)
                write_bytes(symbols['rk3539_read_fault_info'], struct.pack('<3Q', *fake))
                assert fault_info() == fake
                assert memory_read(0xfafd1000, 1)[0] == 0
                assert fault_info() == (0, 0, 0)
                print('PASS: fault diagnostic transport and clearing (injected state)')
                if args.first_stage:
                    if args.jump_test:
                        control(0x00005540, 0, 0, 0)
                        wait_for(lambda: trace.exists() and '0xffff2308:' in trace.read_text(errors='replace').lower(),
                                 'branch to synthetic ROM address')
                        print('PASS: jump request completed and execution reached 0xffff2308 (synthetic ROM)')
                        return
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                        sock.settimeout(15)
                        sock.connect(str(qmp_path))
                        stream = sock.makefile('r')
                        assert 'QMP' in json.loads(stream.readline())
                        sock.sendall(b'{"execute":"qmp_capabilities"}\n')
                        assert 'return' in json.loads(stream.readline())
                        control(0x00005340, 0, 0, 0)
                        while True:
                            message = json.loads(stream.readline())
                            if message.get('event') == 'RESET':
                                break
                    print('PASS: vendor EP0 reset triggers modeled system reset')
                return

            # test operation: the known 0xa5-xor pattern.
            data, status = transaction(2, 0, 128)
            assert status == 0 and data == bytes(i ^ 0xA5 for i in range(128)), \
                (status, data[:16].hex())
            print("PASS: test operation pattern")

            # read operation: dump the synthetic bootrom window and compare
            # byte for byte against a QMP ground-truth dump.
            dump_bootrom(qmp_path, ground)
            print(f"PASS: bootrom dump verified "
                  f"({BOOTROM_SIZE // 1024} KiB, {BOOTROM_SIZE // CHUNK} transfers)")

            # Unmapped memory: the per-byte abort handler reports a fault.
            data, status = transaction(1, BOOTROM_BASE + BOOTROM_SIZE, 64)
            assert status == 2 and data == b"", (status, data.hex())
            print("PASS: unreadable memory reports fault status")

            # Malformed request: rejected without touching memory.
            bulk_out(struct.pack("<IIQI", 0xDEADBEEF, 1, 0, 16))
            bulk_in(16)
            assert read(in_dst) == 0x31535252 and read(in_dst + 4) == 1, \
                [hex(read(in_dst + i * 4)) for i in range(4)]
            print("PASS: malformed request rejected")

            # reset operation: the probe drives the machine back to the
            # maskrom-equivalent boot path; QEMU resets and re-enters the
            # payload, which re-initializes the gadget. The re-initialized
            # probe enables only EP0 (DALEPENA 3), unlike the stuck 0xF.
            assert read(0xFC00C720) == 0xF
            transaction(3, 0, 0)
            wait_for(lambda: read(0xFC00C720) == 3 and read(0xFC00C704) >> 31,
                     "gadget re-initialized after reset", timeout=30)
            print("PASS: reset operation re-runs the boot path")
            print("ALL PASS: RK3539 standalone BootROM dumper (QEMU)")
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)
            stderr = proc.stderr.read()
            if stderr.strip():
                print("qemu stderr:", stderr, file=sys.stderr)


if __name__ == "__main__":
    main()
