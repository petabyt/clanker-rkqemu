#!/usr/bin/env python3
"""Prepare experimental vendor-display RAM inputs; not a hardware safety gate."""
import argparse
import hashlib
from pathlib import Path
import struct
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--full-resolution-logo', action='store_true', help='use a native 1920x1080 RAM logo')
parser.add_argument('--snapshot-esmart0', action='store_true', help='include ESmart0 pitch and scaler in the USB snapshot')
parser.add_argument('--output', type=Path, required=True, help='new output directory')
parser.add_argument('--rig-elf', type=Path, required=True)
parser.add_argument('--rk-driver', action='store_true', help='replace U-Boot BL33 with the experimental rk HDMI driver')
parser.add_argument('--rk-minimal', action='store_true', help='use an EL2 USB-only probe with no display access')
parser.add_argument('--direct-el3', action='store_true', help='experimental U-Boot EL3 without BL31/BL32')
parser.add_argument('--direct-el3-console', action='store_true', help='buffer vendor console for USB after display setup')
parser.add_argument('--direct-el3-stock-security', action='store_true', help='replay captured stock security writes before EL3 U-Boot')
args = parser.parse_args()
if args.direct_el3_stock_security:
    args.direct_el3 = True
if args.direct_el3_console:
    args.direct_el3 = True
if args.rk_minimal:
    args.rk_driver = True
if args.output.exists():
    parser.error('output already exists')

image = ROOT / 'images/rk3539/s13-android-emmc.img'
def blob(offset, length, digest):
    with image.open('rb') as f:
        f.seek(0x800000 + offset)
        data = f.read(length)
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f'unexpected vendor image at {offset:#x}')
    return data

bl31 = bytearray(blob(0x16ae00, 0x18fe2, '1680b69539a902554d30db8b45c8d39ebf91b00dc4ccd667fa57d450b0faf05a'))
pmu = blob(0x183e00, 0x1cac, '252f2ae2c8d73281c6f8d28093675b7e96bc8198ab427c7a0d4f2088bb1d5994')
tee = blob(0x185c00, 0x95010, '9f4d218f1695286dbcfd0a1f9e9d588c0954be6d61088609beb2fb9680bd0685')
uboot = bytearray(blob(0x1200, 0x169b08, '8757ef2711eafcdf4d0eb952f4f68d34e60da3b0a86b616ae86428a19dcd6a8f'))
symbols = {}
for line in subprocess.check_output(['aarch64-linux-gnu-nm', '-n', str(args.rig_elf)], text=True).splitlines():
    fields = line.split()
    if len(fields) == 3 and fields[2] in ('rk3539_rig_usb_service', 'rk3539_usb_log_put'):
        symbols[fields[2]] = int(fields[0], 16)
if len(symbols) != 2 or any(not 0xfafe4000 <= v < 0xfafeb000 for v in symbols.values()):
    raise ValueError('unexpected resident gadget symbols')

def command(*cmd):
    subprocess.run(list(map(str, cmd)), check=True)

with tempfile.TemporaryDirectory(prefix='vendor-display-') as directory:
    tmp = Path(directory)
    def assemble(source, address, options=(), definitions=()):
        obj, elf, binary = (tmp / n for n in ('temp.o', 'temp.elf', 'temp.bin'))
        command('aarch64-linux-gnu-as', *options, '-o', obj, ROOT / source)
        command('aarch64-linux-gnu-ld', '-Ttext', hex(address), *definitions, '-o', elf, obj)
        command('aarch64-linux-gnu-objcopy', '-O', 'binary', elf, binary)
        return binary.read_bytes()

    mapping = assemble('scripts/rk3539-bl31-elf-map.S', 0x52f84,
                       ('--defsym', 'KEEP_GADGET=1'),
                       ('--defsym', 'mmap_add_region=0x451cc', '--defsym', 'mmap_add_platform=0x45200'))
    service = assemble('scripts/rk3539-bl31-elf-service.S', 0x700000,
        ('--defsym', 'KEEP_GADGET=1', '--defsym', 'QUIET_RECOVERY=1', '--defsym', 'SERROR_DIAG=0',
         '--defsym', 'RECOVERY_UART_CHECK=0', '--defsym', 'SERROR_RECOVERY=0'),
        ('--defsym', 'bl31_exit=0x4e8d8', '--defsym', 'bl31_serror=0',
         '--defsym', 'bl31_fast=0x4e094', '--defsym', 'bl31_standard=0x4e09c',
         '--defsym', f'rk_usb_service={symbols["rk3539_rig_usb_service"]}',
         '--defsym', f'rk_log_put={symbols["rk3539_usb_log_put"]}'))
    logo_hook = assemble('scripts/rk3539-vendor-ram-logo.S', 0x20691c)
    if args.direct_el3_stock_security:
        security = assemble('scripts/rk3539-vendor-el3-security.S', 0x700000)
    entry_obj = tmp / 'snapshot-entry.o'
    snapshot_obj = tmp / 'snapshot.o'
    snapshot_elf = tmp / 'snapshot.elf'
    snapshot_bin = tmp / 'snapshot.bin'
    command('aarch64-linux-gnu-as', *(['--defsym', 'DIRECT_EL3=1'] if args.direct_el3 else []), '-o', entry_obj, ROOT / 'scripts/rk3539-vendor-snapshot-entry.S')
    command('aarch64-linux-gnu-gcc', '-Os', '-ffreestanding', '-fno-stack-protector', '-fno-pie',
            '-mgeneral-regs-only', *(['-DDIRECT_EL3'] if args.direct_el3 else []),
            *(['-DDIRECT_EL3_CONSOLE'] if args.direct_el3_console else []),
            *(['-DSNAPSHOT_ESMART0'] if args.snapshot_esmart0 else []), '-c', ROOT / 'scripts/rk3539-vendor-snapshot.c', '-o', snapshot_obj)
    command('aarch64-linux-gnu-ld', '-Ttext', '0x11000000', '-e', '_start', '-o', snapshot_elf, entry_obj, snapshot_obj,
            *([f'--defsym=rk3539_rig_usb_service={symbols["rk3539_rig_usb_service"]}', f'--defsym=rk3539_usb_log_put={symbols["rk3539_usb_log_put"]}'] if args.direct_el3 else []))
    entry_symbols = subprocess.check_output(['aarch64-linux-gnu-nm', '-n', str(snapshot_elf)], text=True)
    assert any(line.split()[0] == '0000000011000000' and line.split()[-1] == '_start'
               for line in entry_symbols.splitlines())
    command('aarch64-linux-gnu-objcopy', '-O', 'binary', snapshot_elf, snapshot_bin)
    recovery = snapshot_bin.read_bytes()
    assert len(mapping) <= 0x7c and len(service) <= 0x1000 and len(logo_hook) <= 0x200
    assert bl31[0xe090:0xe094] == struct.pack('<I', 0x36f80060)
    assert bl31[0x59f8:0x59fc] == struct.pack('<I', 0x97fffe02)
    assert not any(bl31[0x12f84:0x12f84 + len(mapping)])
    struct.pack_into('<I', bl31, 0x59f8, 0x94000000 | ((0x52f84 - 0x459f8) >> 2))
    struct.pack_into('<I', bl31, 0xe090, 0x14000000 | ((0x700000 - 0x4e090) >> 2))
    bl31[0x12f84:0x12f84 + len(mapping)] = mapping
    uboot[0x691c:0x691c + len(logo_hook)] = logo_hook
    if args.direct_el3_console:
        obj, elf, binary = tmp / 'console.o', tmp / 'console.elf', tmp / 'console.bin'
        command('aarch64-linux-gnu-as', '-o', obj, ROOT / 'scripts/rk3539-vendor-console-hook.S')
        command('aarch64-linux-gnu-ld', '-Ttext', '0x201554', '--defsym=putc_return=0x27670c',
                '--defsym=puts_return=0x2768ac', '-e', 'putc_hook', '-o', elf, obj)
        names = subprocess.check_output(['aarch64-linux-gnu-nm', '-n', str(elf)], text=True)
        addresses = {line.split()[2]: int(line.split()[0], 16) for line in names.splitlines() if len(line.split()) == 3}
        command('aarch64-linux-gnu-objcopy', '-O', 'binary', elf, binary)
        hook = binary.read_bytes()
        assert len(hook) <= 0x200 and not any(uboot[0x1554:0x1554 + len(hook)])
        uboot[0x1554:0x1554 + len(hook)] = hook
        for offset, expected, target in ((0x76708, 0x7100281f, addresses['putc_hook']),
                                         (0x768a8, 0xaa1203e1, addresses['puts_hook'])):
            assert struct.unpack_from('<I', uboot, offset)[0] == expected
            struct.pack_into('<I', uboot, offset, 0x14000000 | (((target - (0x200000 + offset)) >> 2) & 0x3ffffff))
    old = b'bootcmd=boot_android ${devtype} ${devnum};boot_fit;run distro_bootcmd;'
    assert uboot.count(old + b'\0') == 1
    uboot = uboot.replace(old + b'\0', b'bootcmd=go 11000000'.ljust(len(old), b' ') + b'\0')
    dtb = tmp / 'control.dtb'
    command('dtc', '-q', '-I', 'dts', '-O', 'dtb', '-o', dtb, ROOT / 'tv_rk3539_stick_stock.dts')
    for node in ('/soc/mmc@fde10000', '/soc/mmc@fde00000', '/soc/mmc@fdd00000',
                 '/soc/mmc@fdd10000', '/soc/spi@fde20000', '/soc/nand-controller@fde30000',
                 '/soc/usb@fc000000'):
        command('fdtput', '-t', 's', dtb, node, 'status', 'disabled')
    if args.direct_el3:
        for node in ('/firmware/scmi', '/firmware/optee'):
            command('fdtput', '-t', 's', dtb, node, 'status', 'disabled')
    if args.direct_el3_console:
        command('fdtput', '-c', dtb, '/reserved-memory/usb-console@12000000')
        command('fdtput', '-t', 'x', dtb, '/reserved-memory/usb-console@12000000', 'reg', '12000000', '1004')
    control = dtb.read_bytes()
    if args.rk_driver:
        rk = ROOT / 'futo-bootloader/rk'
        flags = ['-Os', '-ffreestanding', '-fno-stack-protector', '-fno-pie',
                 '-mgeneral-regs-only', '-ffunction-sections', '-fdata-sections', '-I' + str(rk / 'src')]
        sources = [
            (ROOT / 'scripts/rk3539-vendor-driver-entry.S', []),
            (ROOT / 'scripts/rk3539-vendor-driver-report.c', []),
            (rk / 'src/rk3539/hdmi-el2.c', ['-DRK3539_HDMI_VENDOR_BL33', '-DRK3539_HDMI_QUIET',
                 '-DRK3539_HDMI_CLOCK_PROBE', '-DRK3539_HDMI_AVI_READBACK',
                 '-DRK3539_HDMI_STOCK_DITHER', '-DRK3539_HDMI_STOCK_FB']),
            (rk / 'src/rk3539/hdmi.c', ['-DRK3539_HDMI_LATE_AVI', '-DRK3539_HDMI_STOCK_AVI']),
            (rk / 'src/rk3588/vop2.c', ['-DRK3539_HDMI_STOCK_DITHER', '-DRK3539_HDMI_STOCK_FB']),
        ]
        if args.rk_minimal:
            sources = sources[:2] + [(ROOT / 'scripts/rk3539-vendor-minimal.c', [])]
        objects = []
        for i, (source, defines) in enumerate(sources):
            obj = tmp / f'driver-{i}.o'
            command('aarch64-linux-gnu-gcc', *flags, *defines, '-c', source, '-o', obj)
            objects.append(obj)
        elf, binary = tmp / 'driver.elf', tmp / 'driver.bin'
        command('aarch64-linux-gnu-ld', '--gc-sections', '-Ttext', '0x200000', '-e', '_start', *objects, '-o', elf)
        command('aarch64-linux-gnu-objcopy', '-O', 'binary', elf, binary)
        driver = binary.read_bytes()
        assert len(driver) < 0x100000

width, height = (1920, 1080) if args.full_resolution_logo else (640, 360)
row = b''.join(bytes((0, 255 if x < width // 2 else 0, 255 if x >= width // 2 else 0)) for x in range(width))
pixels = row * height
size = 54 + len(pixels)
assert size == 54 + width * height * 3
logo = (b'BM' + struct.pack('<IHHI', size, 0, 0, 54) +
        struct.pack('<IiiHHIIiiII', 40, width, height, 1, 24, 0, len(pixels), 2835, 2835, 0, 0) + pixels)
params = [0] * 64
for i, value in {0: 0x300103, 1: 0x3d60040, 2: 0x3d600e0, 3: 0x3d60058,
                 4: 0x3d60088, 5: 0x3d60070, 6: 0x180102, 9: 0x180102,
                 12: 0x180102, 15: 0x100580101, 16: 0x200000, 17: 0x3c9,
                 26: 0x580101, 27: 0x8400000, 28: 0x3c5}.items():
    params[i] = value
args.output.mkdir(parents=True)
files = {'bl31.bin': bl31, 'pmu.bin': pmu, 'bl32.bin': tee,
         'uboot.bin': driver if args.rk_driver else uboot + bytes(-len(uboot) % 8) + control,
         'service.bin': service, 'logo.bmp': logo, 'recovery.bin': recovery,
         'params.bin': struct.pack('<64Q', *params)}
if args.direct_el3_console:
    files['console-buffer.bin'] = bytes(4100)
if args.direct_el3_stock_security:
    files['security.bin'] = security
for name, data in files.items():
    (args.output / name).write_bytes(data)
    print(f'{name}: {len(data)} bytes sha256={hashlib.sha256(data).hexdigest()}')
print('Experimental only: run matching QEMU gates before any hardware test.')
