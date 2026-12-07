#!/usr/bin/env python3
"""Prepare the stock stick DT for a RAM-only, firmware-owned USB boot."""
import argparse
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parent.parent
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--output', type=Path, required=True)
parser.add_argument('--reference-hdmi-phy', action='store_true',
                    help='try the RK3538 reference PHY tuning instead of driver defaults')
parser.add_argument('--disable-tve', action='store_true', help='diagnostic: disable the TV encoder')
args = parser.parse_args()

def put(*values):
    subprocess.run(['fdtput', *map(str, values)], check=True)

subprocess.run(['dtc', '-q', '-I', 'dts', '-O', 'dtb', '-o', str(args.output),
                str(ROOT / 'tv_rk3539_stick_stock.dts')], check=True)
# Use the 8250 console path that mirrors Linux output through resident USB.
put('-t', 's', args.output, '/soc/serial@fdc50000', 'status', 'okay')
put('-t', 's', args.output, '/fiq-debugger', 'status', 'disabled')
for node in ('/soc/usb@fc000000', '/soc/sram@fafd0000', '/soc/rkvdec@fda10100',
             '/soc/usb2-phy@fdba0000', '/soc/usb@fc100000', '/soc/usb@fc180000',
             '/soc/mmc@fdd00000', '/soc/mmc@fdd10000', '/soc/mmc@fde00000',
             '/soc/mmc@fde10000', '/soc/spi@fddb0000', '/soc/spi@fde20000',
             '/soc/spi@fdfe0000', '/soc/nand-controller@fde30000',
             '/reserved-memory/ramoops@110000'):
    put('-t', 's', args.output, node, 'status', 'disabled')
if args.disable_tve:
    put('-t', 's', args.output, '/soc/tve@fdbf0000', 'status', 'disabled')
if args.reference_hdmi_phy:
    # From rk3538.dtsi; the stick's stock tree omits this override.
    table = [
        [165000000, 0x06, 0x08, 0x16, 0x16, 0, 0x76, 0x83, 0x0e, 0x0e, 0, 0, 0, 0, 0],
        [185625000, 0x06, 0x08, 0x16, 0x16, 0, 0x76, 0x83, 0x0e, 0x0e, 0, 0, 0, 0, 0],
        [340000000, 0x09, 0x0b, 0x1b, 0x1b, 0, 0x76, 0x83, 0x24, 0x24, 0, 0, 0, 0, 0],
        [371250000, 0x09, 0x0b, 0x0d, 0x1a, 0, 0x76, 0x83, 0x18, 0x33, 1, 0, 0, 0, 0],
        [594000000, 0x09, 0x0b, 0x0d, 0x1a, 0, 0x76, 0x83, 0x18, 0x33, 1, 0, 0, 0, 0],
    ]
    put('-t', 'x', args.output, '/soc/phy@fdb80000', 'rockchip,phy-table',
        *(f'{value:x}' for row in table for value in row))

# Three disjoint no-map regions reserve the full first 2 MiB. SCMI is
# deliberately its own region: its driver maps it as shared I/O memory.
for name, address, size in (('rk-el3-low@0', 0, 0x10f000),
                            ('rk-scmi@10f000', 0x10f000, 0x1000),
                            ('rk-el3-low@110000', 0x110000, 0xf0000),
                            ('rk-el3-service@700000', 0x700000, 0x1000),
                            ('rk-log@710000', 0x710000, 0x2000),
                            ('rk-optee@8400000', 0x8400000, 0xe00000),
                            ('qtest-usb@20000000', 0x20000000, 0x100000)):
    node = '/reserved-memory/' + name
    put('-c', args.output, node)
    put('-t', 'x', args.output, node, 'reg', f'{address:x}', f'{size:x}')
    put(args.output, node, 'no-map')
