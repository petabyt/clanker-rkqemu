# rkqemu

Qemu platform support implemented for the RK3588. Goal is to get unmodified Armbian Ubuntu images booting to desktop.

Mostly done by GLM5.3. I gave it the RK3588 TRM (thanks [Axl Rose](https://github.com/axlrose/rkdocs)) and ARM v8a profile spec split up into text files for referencing.

- [x] Emulate 16gb LPDDR5 + DDR training
- [x] HDMI, eDP (mostly a no-op; framebuffer is read directly from VOP2)
- [x] Limited VOP2 emulation of layer systems
- [x] GPIO, IOMUX, PMU, sha256 crypto, etc
- [x] VirtIO GPU acceleration through PCI bus (Mali is not implemented)
- [x] Limited rkvdec h264 emulation through host libavcodec
- [ ] NPU - possibly incorporate research from https://github.com/widgetii/orangepi5plus-npu
- [ ] RK3399
- [x] RK3538/RK3539
- [ ] RK3528/RK3518
- [ ] RK3568

The most difficult parts of working with the RK3588, like PHY setup, DRAM training, clocks, power managements, and HDMI drivers, are basically no-ops
and have next to no emulation. Everything else can be modelled after kernel and ATF drivers, which is pretty easy to do.

Milestones I gave the LLM:
1. Get my [rk bootloader](https://github.com/petabyt/rk) working
2. Get the proprietary DDR image working
  - This is only naively implemented, in order to pass through the code. It doesn't emulate a DRAM controller.
3. Get EDKII working
4. Get ATF working
5. Get minimal Linux/busybox working
6. Boot unmodified Armbian images

![booting armbian](notes/Screenshot_20261105_013558.png)

Build system is setup so that a small patch (qemu.patch) is applied to the qemu submodule, and src/ is symlinked to `qemu/hw/arm/rk3588`

```
# Run a genbook image (based on the rk bootloader)
./rk3588-qemu-x86_64.AppImage -M rk3588 -bios rk/genbook_demo.img -display gtk -serial stdio

# Run a stock Armbian image with a GPU attached to PCI bus (native HDMI disconnected)
./rk3588-qemu-x86_64.AppImage \
  -M rk3588,pcie-experimental=on,hdmi-connected=off \
  -device virtio-gpu-gl-pci,id=vgpu,bus=dw-pcie,addr=0.0,multifunction=on,xres=1280,yres=720 \
  -device virtio-keyboard-pci,bus=dw-pcie,addr=0.1 \
  -device virtio-tablet-pci,bus=dw-pcie,addr=0.2 \
  -netdev user,id=net0 \
  -device virtio-net-pci,netdev=net0,bus=dw-pcie,addr=0.3 \
  -drive if=sd,format=raw,file=Armbian_26.8.1_Orangepi5_resolute_current_6.18.43_kde-plasma_desktop.img \
  -display gtk,gl=on -serial stdio -monitor none

```

16gb Orange Pi 5 is the current testing device. The Armbian image I tested with can be downloaded [here](https://armbian.com/boards/orangepi5).
