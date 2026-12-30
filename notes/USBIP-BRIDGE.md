# USB/IP gadget bridge (opt-in QEMU prototype)

Status: basic prototype working (2026-12-07), QEMU-only. Experimental
local-experiment device — not intended for upstream QEMU.

## What it is

`src/usbip.c` defines a SysBus device `rk-usbip-bridge` that
provides a USB bus for the shared `rk3588-otg-gadget` device and exports
that gadget over TCP using the Linux USB/IP wire protocol (subset:
OP_REQ_DEVLIST, OP_REQ_IMPORT, USBIP_CMD_SUBMIT/RET_SUBMIT,
USBIP_CMD_UNLINK/RET_UNLINK, version 0x0111). One client at a time,
loopback bind (`127.0.0.1:3240` default), no isochronous.

USB/IP is the active OTG test transport. The bridge is created only by an
explicit machine property, so normal boots do not open a listener:

    -M rk3539,usbip-server=on   # bus rk3539-usbip.0
    -M rk3588,usbip-server=on   # bus rk3588-usbip.0
    -device rk3588-otg-gadget,bus=rk3539-usbip.0,port=1

Host side (once kernel vhci + `usbip` tools are available):

    usbip list -r 127.0.0.1 && usbip attach -r 127.0.0.1 -b 1-1

The intended end state is one Python host tool speaking the same `rk`
protocol over direct USB, boardserver's USB/IP relay, and this QEMU
bridge; `futo-bootloader/rk/tools/usbip-maskrom.py` already speaks
direct/boardserver USB/IP for the MaskROM path.

## How it maps to QEMU's USB core

- The bridge registers one HIGH-speed port; the gadget model attaches
  to it when the guest enables pullup (`usb_device_attach` -> state
  ATTACHED). A real host resets the port before enumeration, so the
  bridge lazily calls `usb_device_reset()` before the first packet;
  without it `usb_handle_packet()` asserts on state != DEFAULT.
- NAK'd packets stay in USB_PACKET_SETUP and are re-submitted from a
  200 us virtual timer (also kicked by port wakeup) — NAK is never
  exposed on the wire, matching usbip-host semantics.
- Synchronous completions are finished by the bridge itself (HCD duty);
  ASYNC completions arrive via USBPortOps.complete.
- Short OUT slices commit and continue until the URB is consumed.
- Replies are queued and drained through a write handler so the main
  loop never blocks.

## Evidence (all from scripts/test-rk3539-usbip.py, rc=0)

QEMU end-to-end against the standard qemu-rig guest (`-M
rk3539,usbip-server=on`, no xHCI): TCP accept; DEVLIST reports
1-1 2207:353a high-speed; IMPORT; GET_DESCRIPTOR device + configuration;
SET_ADDRESS; SET_CONFIGURATION; rig MAGIC command protocol with state
read back over the 0xc0/0x56 control request; 122 bulk DATA packets
uploading the 60304-byte stock DDR blob, byte-verified in guest RAM via
QMP pmemsave; DDR executed (`ddr_ok=1`); bulk IN delivered the firmware
greeting `Hello world\n` byte-exact; CMD_UNLINK answered.

`make test-rk-dwc3` exercises USB/IP attach, detach and reset on both
machines using qtest to drive the DWC3 registers. The legacy xHCI-backed
diagnostics are under `experiments/legacy-dwc3-xhci/`; their more specialized
boot and firmware scenarios are not covered by these USB/IP tests.

## Limitations / not verified

- Stock `usbip attach` (kernel vhci) has NOT been run against the
  bridge — no usbip userspace tools or vhci module in this container.
  IMPORT layout matches the known-good `usbip-maskrom.py` parsing;
  DEVLIST interface-record layout is spec-derived and verified only by
  the test's own client.
- UNLINK reply path tested only for a nonexistent target URB;
  cancellation of a truly in-flight packet is untested.
- Isochronous transfers unsupported; `qemu.patch` covers
  `hw/arm/meson.build` (device code itself lives in ./src).
- The bridge is a test transport, not the intended normal `rk`
  payload-loading contract.
