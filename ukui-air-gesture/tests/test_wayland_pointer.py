import struct
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app/python'))
from wayland_pointer import WaylandPointer


class WaylandPointerTest(unittest.TestCase):
    def setUp(self):
        self.pointer = WaylandPointer.__new__(WaylandPointer)
        self.pointer.sock = Mock()

    @patch('wayland_pointer.time.monotonic', return_value=1.25)
    def test_press_and_release_use_requested_evdev_code_followed_by_frame(self, _clock):
        for code, options in ((0x110, {}), (0x111, {'button_code': WaylandPointer.BTN_RIGHT})):
            for pressed in (True, False):
                with self.subTest(code=code, pressed=pressed):
                    self.pointer.update(None, pressed, **options)
                    payload, = self.pointer.sock.sendall.call_args.args
                    self.assertEqual(struct.unpack('=7I', payload),
                                     (self.pointer.POINTER, (20 << 16) | 2, 1250, code, int(pressed),
                                      self.pointer.POINTER, (8 << 16) | 4))

    def test_unknown_button_is_not_sent(self):
        with self.assertRaises(ValueError):
            self.pointer.update((.25, .5), True, button_code=99)
        self.pointer.sock.sendall.assert_not_called()


if __name__ == '__main__':
    unittest.main()
