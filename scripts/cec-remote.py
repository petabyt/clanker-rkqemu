#!/usr/bin/env python3
"""Host-side remote for the opt-in Rockchip HDMI-CEC virtual TV."""

import argparse
from pathlib import Path
import socket
import subprocess
import tempfile


BUTTONS = dict(up=b'u', down=b'd', left=b'l', right=b'r', ok=b'o', back=b'b')
STATUS = {
    b'R': 'CEC: Ready',
    b'W': 'Waiting for guest CEC address',
    b'B': 'Waiting for guest to read the tap',
    b'K': 'Tap accepted',
    b'E': 'Unknown command',
    b'': 'Not connected to QEMU',
}


class Remote:
    def __init__(self, path):
        self.path = path
        self.sock = None

    def close(self):
        if self.sock is not None:
            self.sock.close()
            self.sock = None

    def request(self, command):
        try:
            if self.sock is None:
                self.sock = socket.socket(socket.AF_UNIX)
                self.sock.settimeout(0.1)
                self.sock.connect(str(self.path))
            self.sock.sendall(command)
            reply = self.sock.recv(1)
            if reply in STATUS and reply:
                return reply
        except OSError:
            pass
        self.close()
        return b''


def show(root, remote, process=None):
    from tkinter import ttk

    root.title('CEC Remote')
    root.resizable(False, False)
    root.bind('<Escape>', lambda event: root.destroy())

    frame = ttk.Frame(root, padding=12)
    frame.grid()
    widgets = []
    ready = False

    def update(reply):
        nonlocal ready
        ready = reply in (b'R', b'K')
        status.config(text=STATUS[reply])
        for widget in widgets:
            widget.state(['!disabled' if ready else 'disabled'])

    def poll():
        if process is not None and process.poll() is not None:
            root.destroy()
            return
        update(remote.request(b'?'))
        root.after(300, poll)

    def tap(name):
        if ready:
            update(remote.request(BUTTONS[name]))
        return 'break'

    for name, label, key, row, col in (
        ('up', 'Up', 'Up', 0, 1),
        ('left', 'Left', 'Left', 1, 0),
        ('ok', 'OK', 'Return', 1, 1),
        ('right', 'Right', 'Right', 1, 2),
        ('down', 'Down', 'Down', 2, 1),
        ('back', 'Back', 'BackSpace', 3, 1),
    ):
        widget = ttk.Button(frame, text=label, width=8,
                            command=lambda name=name: tap(name))
        widget.grid(row=row, column=col, padx=2, pady=2)
        widgets.append(widget)
        root.bind(f'<{key}>', lambda event, name=name: tap(name))

    status = ttk.Label(frame, anchor='center', width=34)
    status.grid(row=4, column=0, columnspan=3, pady=(8, 0))
    poll()
    root.mainloop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--socket', type=Path, help='connect to an existing QEMU')
    source.add_argument('--launch', nargs=argparse.REMAINDER, metavar='QEMU',
                        help='launch QEMU with the remaining arguments')
    parser.add_argument('--tap', choices=BUTTONS, help='send one tap without a GUI')
    args = parser.parse_args()

    if args.tap:
        if args.socket is None:
            parser.error('--tap requires --socket')
        remote = Remote(args.socket)
        try:
            reply = remote.request(BUTTONS[args.tap])
            print(STATUS[reply])
            return int(reply != b'K')
        finally:
            remote.close()

    if args.launch == []:
        parser.error('--launch requires a QEMU command')
    try:
        import tkinter
    except ImportError:
        parser.exit(1, 'The remote window needs Python Tk (python3-tk on Debian).\n')
    try:
        root = tkinter.Tk()
    except tkinter.TclError as exc:
        parser.exit(1, f'Cannot open the remote window: {exc}\n')

    if args.launch is not None:
        # The socket lives in a private directory and only accepts local clients.
        with tempfile.TemporaryDirectory(prefix='rk-cec-') as tmp:
            path = Path(tmp) / 'remote.sock'
            qemu_path = str(path).replace(',', ',,')
            command = [*args.launch,
                       '-chardev', f'socket,id=cec,path={qemu_path},server=on,wait=off',
                       '-global', 'rk3588-dw-hdmi-qp.cec-remote=cec']
            remote = Remote(path)
            try:
                process = subprocess.Popen(command)
            except OSError as exc:
                parser.exit(1, f'Cannot launch QEMU: {exc}\n')
            try:
                show(root, remote, process)
            finally:
                remote.close()
            # Closing the remote does not stop the VM.
            return process.wait()

    remote = Remote(args.socket)
    try:
        show(root, remote)
    finally:
        remote.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
