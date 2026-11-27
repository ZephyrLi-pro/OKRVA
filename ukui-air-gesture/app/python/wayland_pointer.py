"""Persistent, absolute wlroots virtual pointer on the desktop session's socket.

The interfaces used here (display/registry/callback plus the virtual
pointer extension) transfer only words and strings, never file descriptors.
Object IDs are allocated once per connection. No screen size probe is needed.
"""
import os
import socket
import struct
import time
from pathlib import Path


def _words(*values):
    return struct.pack('=' + 'I' * len(values), *values)


def _message(obj, opcode, payload=b''):
    return _words(obj, (8 + len(payload)) << 16 | opcode) + payload


def _string(value):
    data = value + b'\0'
    return _words(len(data)) + data + bytes(-len(data) % 4)


class WaylandPointer:
    INTERFACE = b'zwlr_virtual_pointer_manager_v1'
    DISPLAY, REGISTRY, DISCOVERED, MANAGER, POINTER, CREATED = range(1, 7)
    BTN_LEFT = 0x110
    BTN_RIGHT = 0x111
    EXTENT = 65535

    def __init__(self):
        endpoint = Path(os.environ.get('WAYLAND_DISPLAY') or 'wayland-0')
        if not endpoint.is_absolute():
            runtime = os.environ.get('XDG_RUNTIME_DIR')
            if not runtime:
                raise OSError('XDG_RUNTIME_DIR is unavailable')
            endpoint = Path(runtime) / endpoint
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(.4)
        self.manager_global = None
        try:
            self.sock.connect(str(endpoint))
            self.sock.sendall(_message(self.DISPLAY, 1, _words(self.REGISTRY)))
            self._roundtrip(self.DISCOVERED)
            if self.manager_global is None:
                raise OSError('compositor does not advertise ' + self.INTERFACE.decode())
            bind = _words(self.manager_global) + _string(self.INTERFACE) + _words(1, self.MANAGER)
            # wl_registry.bind and manager.create_virtual_pointer(NULL, id).
            self.sock.sendall(_message(self.REGISTRY, 0, bind)
                              + _message(self.MANAGER, 0, _words(0, self.POINTER)))
            self._roundtrip(self.CREATED)
        except BaseException:
            self.sock.close()
            raise

    def _read(self, size):
        result = bytearray()
        while len(result) < size:
            chunk = self.sock.recv(size - len(result))
            if not chunk:
                raise OSError('Wayland compositor disconnected')
            result.extend(chunk)
        return result

    def _roundtrip(self, callback):
        self.sock.sendall(_message(self.DISPLAY, 0, _words(callback)))
        deadline = time.monotonic() + .5
        while time.monotonic() < deadline:
            obj, header = struct.unpack('=II', self._read(8))
            opcode, size = header & 0xffff, header >> 16
            if size < 8 or size % 4:
                raise OSError('invalid Wayland event header')
            data = self._read(size - 8)
            if obj == self.DISPLAY and opcode == 0:
                raise OSError('Wayland protocol error: ' + data[12:].rstrip(b'\0').decode(errors='replace'))
            if obj == callback and opcode == 0:
                return
            if obj == self.REGISTRY and opcode == 0 and len(data) >= 16:
                name, length = struct.unpack_from('=II', data)
                if data[8:8 + length] == self.INTERFACE + b'\0':
                    self.manager_global = name
            if obj == self.REGISTRY and opcode == 1 and _words(self.manager_global or 0) == data:
                self.manager_global = None
        raise TimeoutError('Wayland virtual pointer setup timed out')

    def update(self, position=None, button=None, *, button_code=BTN_LEFT):
        stamp = int(time.monotonic() * 1000) & 0xffffffff
        batch = bytearray()
        if position is not None:
            x, y = (round(value * self.EXTENT) for value in position)
            batch += _message(self.POINTER, 1, _words(stamp, x, y, self.EXTENT, self.EXTENT))
        if button is not None:
            if button_code not in (self.BTN_LEFT, self.BTN_RIGHT):
                raise ValueError('unsupported virtual pointer button')
            batch += _message(self.POINTER, 2, _words(stamp, button_code, int(button)))
        self.sock.sendall(batch + _message(self.POINTER, 4))  # frame

    def close(self):
        # Wait until the compositor has processed a preceding button release.
        # Closing immediately can drop queued requests when the peer sees HUP.
        try:
            self._roundtrip(self.CREATED + 1)
        except OSError:
            pass
        finally:
            self.sock.close()
