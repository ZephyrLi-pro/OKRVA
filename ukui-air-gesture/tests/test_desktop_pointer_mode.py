from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app/python'))

from desktop_pointer_mode import DesktopPointerMode, active_window
from whiteboard_pointer import foreground_active


class DesktopPointerModeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.runtime = Path(temp.name)
        self.addCleanup(patch.stopall)
        patch.dict('os.environ', WAYLAND_DISPLAY='wayland-0').start()
        self.server = socket.socket(socket.AF_UNIX)
        self.addCleanup(self.server.close)
        self.server.bind(str(self.runtime / 'wayland-0'))

    def test_login_defaults_to_mouse_and_choice_is_session_local(self):
        mode = DesktopPointerMode(self.runtime, Mock(return_value=''))
        self.assertEqual(mode.mode(), 'mouse')
        self.assertEqual(mode.context(1.), 'global')
        mode.set_mode('reading', mode.session())
        self.assertEqual(mode.mode(), 'reading')
        self.assertIsNone(mode.context(2.))
        self.assertIsNone(mode.focus_token())

        mode.set_mode('mouse', mode.session())
        self.assertEqual(mode.context(3.), 'global')
        mode.set_mode('reading', mode.session())
        mode.endpoint.unlink()
        with socket.socket(socket.AF_UNIX) as next_login:
            next_login.bind(str(mode.endpoint))
            self.assertEqual(mode.mode(), 'mouse')
            self.assertEqual(mode.context(4.), 'global')

    def test_toggle_returns_persisted_mode_and_uses_new_login_default(self):
        selector = DesktopPointerMode(self.runtime)
        self.assertEqual(selector.toggle(), 'reading')
        self.assertEqual(DesktopPointerMode(self.runtime).toggle(), 'mouse')
        self.assertEqual(selector.toggle(), 'reading')
        previous_session = selector.session()
        selector.endpoint.unlink()
        with socket.socket(socket.AF_UNIX) as next_login:
            next_login.bind(str(selector.endpoint))
            self.assertEqual(selector.mode(), 'mouse')
            with self.assertRaises(RuntimeError):
                selector.set_mode('reading', previous_session)
            self.assertEqual(selector.toggle(), 'reading')
            self.assertEqual(selector.mode(), 'reading')

    def test_keyboard_cli_and_gesture_toggle_once_each(self):
        selector = DesktopPointerMode(self.runtime)
        read_started = threading.Event()
        release_reader = threading.Event()
        original_read = selector.selected

        def pause_after_read(session):
            current = original_read(session)
            read_started.set()
            self.assertTrue(release_reader.wait(5))
            return current

        selector.selected = pause_after_read
        # Start the real CLI entry point while the gesture already holds the
        # value it is about to change. No session notification is needed here.
        run_cli = ("import desktop_pointer_mode as cli; cli.notify_mode = lambda mode: None; "
                   "print('ready', flush=True); cli.main()")
        env = dict(os.environ, XDG_RUNTIME_DIR=str(self.runtime), PYTHONPATH=str(Path(__file__).resolve().parents[1] / 'app/python'))
        with ThreadPoolExecutor(max_workers=1) as pool:
            gesture = pool.submit(selector.toggle)
            try:
                self.assertTrue(read_started.wait(3))
                with subprocess.Popen([sys.executable, '-B', '-c', run_cli, 'toggle'],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      text=True, env=env) as cli:
                    try:
                        self.assertEqual(cli.stdout.readline(), 'ready\n')
                        with self.assertRaises(subprocess.TimeoutExpired):
                            cli.wait(timeout=.15)
                    finally:
                        release_reader.set()
                    stdout, stderr = cli.communicate(timeout=3)
                    self.assertEqual(cli.returncode, 0, stderr)
                    self.assertEqual(stdout.strip(), '全局手势鼠标')
            finally:
                release_reader.set()
            self.assertEqual(gesture.result(timeout=3), 'reading')
        self.assertEqual(DesktopPointerMode(self.runtime).mode(), 'mouse')

    def test_toggle_reports_unreadable_state_or_missing_session(self):
        selector = DesktopPointerMode(self.runtime)
        selector.marker.write_text('invalid')
        with self.assertRaisesRegex(RuntimeError, '手势模式'):
            selector.toggle()
        self.assertEqual(selector.marker.read_text(), 'invalid')
        selector.set_mode('reading', selector.session())
        self.assertEqual(selector.toggle(), 'mouse')
        selector.endpoint.unlink()
        with self.assertRaisesRegex(RuntimeError, '会话'):
            selector.toggle()

    def test_any_foreground_window_and_desktop_are_enabled_in_mouse_mode(self):
        probe = Mock(side_effect=['', 'pcmanfm-qt: Documents', 'libreoffice-draw: board', 'other-app'])
        draw_active = Mock(side_effect=[False, False, True, False])
        mode = DesktopPointerMode(self.runtime, probe, draw_active=draw_active)
        for t, context in enumerate(('global', 'global', 'draw', 'global'), 1):
            self.assertEqual(mode.context(t), context)
        self.assertEqual(mode.focus_token()[1], 'other-app')

    def test_whiteboard_heartbeat_refreshed_during_wayland_probe(self):
        marker = self.runtime / 'okrva-whiteboard-active'

        def probe():
            marker.write_text('1.02')
            return 'libreoffice-draw: board'

        mode = DesktopPointerMode(self.runtime, probe, draw_active=foreground_active)
        with patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.runtime)), \
                patch('whiteboard_pointer.time.monotonic', return_value=1.03):
            self.assertEqual(mode.context(1.), 'draw')

    def test_mode_switch_skips_window_probes_in_reading_mode(self):
        probe = Mock(return_value='app')
        mode = DesktopPointerMode(self.runtime, probe, draw_active=lambda: True)
        self.assertEqual(mode.context(1.), 'draw')
        mode.set_mode('reading', mode.session())
        self.assertIsNone(mode.context(1.01))
        probe.assert_called_once_with()

    def test_connection_error_pauses_pointer_without_changing_selection(self):
        mode = DesktopPointerMode(self.runtime, Mock(return_value=None))
        self.assertIsNone(mode.context(1.))
        self.assertEqual(mode.mode(), 'mouse')

    @patch('desktop_pointer_mode.subprocess.run')
    def test_compositor_lists_actual_foreground_or_empty_desktop(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, 'pcmanfm-qt: home\n', '')
        self.assertEqual(active_window(), 'pcmanfm-qt: home')
        run.assert_called_once_with(['wlrctl', 'toplevel', 'list', 'state:active'],
                                    capture_output=True, text=True, timeout=.25)
        run.return_value = subprocess.CompletedProcess([], 0, '', '')
        self.assertEqual(active_window(), '')
        run.return_value = subprocess.CompletedProcess([], 1, '', 'Wayland connection failed')
        self.assertIsNone(active_window())
        run.side_effect = subprocess.TimeoutExpired('wlrctl', .25)
        self.assertIsNone(active_window())
