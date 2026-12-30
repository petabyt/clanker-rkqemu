#!/usr/bin/env python3
"""Compatibility entry point for the archived exact-image QEMU gate."""
from pathlib import Path
import runpy

if __name__ == '__main__':
    runpy.run_path(str(Path(__file__).resolve().parents[1] /
                       'experiments/legacy-dwc3-xhci/test-rk3539-usb-read.py'),
                   run_name='__main__')
