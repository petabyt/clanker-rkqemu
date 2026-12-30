# Rockchip HDMI-CEC remote

## Native QEMU device

Add `-device cec-remote` to your normal QEMU command. With the VM display
focused, the arrow keys, Enter, and Backspace send CEC navigation, OK, and
Back. Key-down sends User Control Pressed and key-up sends User Control
Released. Held arrows resend Pressed every 100 ms; OK and Back do not repeat.
No extra window or host script is required. The video output can be HDMI or
virtio-gpu.

```sh
./rk3588-qemu-x86_64.AppImage -M rk3539 -device cec-remote
```

The remote is a fallback: a guest keyboard takes priority. On RK3588,
set `usb-keyboard=off` to remove the board's built-in USB keyboard, and omit
any other emulated keyboards. For example, with a virtio-gpu display:

```sh
./rk3588-qemu-x86_64.AppImage -M rk3588,vgpu=on,usb-keyboard=off \
    -device virtio-gpu-device,id=vgpu -device cec-remote
```

Keep your existing disk and firmware arguments. The guest must still enable
the Rockchip HDMI CEC controller and claim a CEC address, even if the HDMI
controller isn't driving its display.

## Optional host window

`scripts/cec-remote.py` opens a separate host window with arrows, OK, and Back.
When that window is focused, the arrow keys, Enter, and Backspace work as
remote buttons. Esc closes the remote without stopping QEMU. The remote does
not send keyboard events to QEMU, and the QEMU GTK frontend is unchanged.

From the repo root, put `python3 scripts/cec-remote.py --launch` in front of
your usual QEMU command. Use the CEC-enabled AppImage or a fresh `make qemu`
build, and keep your normal disk, firmware, and display arguments. For example:

```sh
python3 scripts/cec-remote.py --launch ./rk3588-qemu-x86_64.AppImage -M rk3539
```

The window needs Python Tk (`python3-tk` on Debian and Ubuntu). When the guest
claims a CEC logical address, the window shows **CEC: Ready**. For a Linux guest
with an enabled HDMI CEC driver, `cec-ctl -d /dev/cec0 --playback` can claim a
playback address if userspace hasn't already configured the adapter. If needed,
use `cec-ctl -d /dev/cec0 --monitor` in the guest to inspect incoming frames.

For a custom launcher, add these options to QEMU (use a socket in a private
directory), then open the remote or send a one-shot tap:

```text
-chardev socket,id=cec,path=/your/private/remote.sock,server=on,wait=off
-global rk3588-dw-hdmi-qp.cec-remote=cec
```

```sh
python3 scripts/cec-remote.py --socket /your/private/remote.sock
python3 scripts/cec-remote.py --socket /your/private/remote.sock --tap up
```

The socket accepts one client at a time. A tap sends CEC User Control Pressed
and Released from the virtual TV at address `0` to the lowest claimed guest
address from `1` through `14`. Back uses the CEC Exit code. The virtual TV
occupies port `1` in the supplied EDID (`1.0.0.0` is the guest's physical
address). It acknowledges guest transmissions addressed to the TV and accepts
broadcasts, but it does not interpret those messages or control real hardware.

`python3 scripts/test-rk-hdmi-cec.py` checks native input and keyboard priority
(including the virtio-gpu console), the socket, EDID, frame contents, receive
locking, and guest interrupt lines on RK3539 and RK3588.
