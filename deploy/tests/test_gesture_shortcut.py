import importlib.util
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from xml.etree import ElementTree as ET

SCRIPT = Path(__file__).resolve().parents[1] / 'helpers' / 'configure-gesture-shortcut.py'
spec = importlib.util.spec_from_file_location('configure_gesture_shortcut', SCRIPT)
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


class GestureShortcutTests(unittest.TestCase):
    def test_existing_xml_is_preserved_byte_for_byte_outside_insertion(self):
        source = (b"<?xml version='1.0'?>\r\n<!-- head -->\r\n<labwc_config>\r\n"
                  b"  <keyboard layoutScope='global'>\r\n\t<!-- keep user's comment -->\r\n"
                  b"    <keybind key='C-h'><action name='Raise' /></keybind>\r\n"
                  b"  </keyboard>\r\n  <theme><name>S&amp;T</name></theme>\r\n</labwc_config>\r\n")
        result = helper.merged(source)
        before, after = source.split(b"layoutScope='global'>")
        self.assertTrue(result.startswith(before + b"layoutScope='global'>"))
        self.assertTrue(result.endswith(after))
        self.assertNotIn(b'\n', result.replace(b'\r\n', b''))
        config = ET.fromstring(result)
        self.assertIsNone(config.find('keyboard/default'))
        self.assertEqual(len(config.findall('keyboard/keybind')), 2)
        self.assertEqual(helper.merged(result), result)

    def test_first_binding_preserves_implicit_or_explicit_defaults(self):
        for source in (b'<labwc_config/>',
                       b'<labwc_config><keyboard/></labwc_config>',
                       b'<labwc_config><keyboard><default/></keyboard></labwc_config>'):
            with self.subTest(source=source):
                result = ET.fromstring(helper.merged(source))
                self.assertEqual(len(result.findall('keyboard/default')), 1)
                self.assertEqual(result.find('keyboard/keybind/action').get('command'), helper.COMMAND)

    def test_legacy_openbox_namespace_and_nested_action_fields(self):
        data = (f'<openbox_config xmlns="http://openbox.org/3.4/rc"><keyboard>'
                f'<keybind key="Mod1-C-G"><action name="Execute"><command>{helper.COMMAND}</command>'
                f'</action></keybind></keyboard></openbox_config>').encode()
        self.assertEqual(helper.merged(data), data)

    def test_conflict_or_duplicate_stays_untouched(self):
        b = '<keybind key="A-C-G"><action name="Execute" command="other"/></keybind>'
        for item in (b, b + b, b + b.replace('other', helper.COMMAND)):
            data = ('<labwc_config><keyboard>' + item + '</keyboard></labwc_config>').encode()
            with self.subTest(item=item), self.assertRaisesRegex(ValueError, 'Ctrl\\+Alt\\+G'):
                helper.merged(data)

    def test_atomic_install_retains_permissions_and_idempotence(self):
        with tempfile.TemporaryDirectory() as here:
            path = Path(here) / 'labwc/rc.xml'
            self.assertTrue(helper.configure(path))
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            path.write_text('<labwc_config><keyboard/></labwc_config>')
            path.chmod(0o640)
            self.assertTrue(helper.configure(path))
            stat1 = path.stat()
            self.assertFalse(helper.configure(path))
            self.assertEqual(stat1.st_ino, path.stat().st_ino)
            self.assertEqual(stat.S_IMODE(stat1.st_mode), 0o640)

    def test_reload_after_validation_and_retry_on_already_installed_file(self):
        with tempfile.TemporaryDirectory() as here:
            root = Path(here)
            path = root / 'rc.xml'
            hits = root / 'reloads'
            labwc = root / 'labwc'
            labwc.write_text('#!/bin/sh\nprintf "%s\\n" "$1" >> "$RELOADS"\nexit "$RETURN_CODE"\n')
            labwc.chmod(0o700)
            env = dict(os.environ, PATH=str(root), RELOADS=str(hits), RETURN_CODE='1')
            cmd = [sys.executable, str(SCRIPT), '--config', str(path)]
            def run(*options):
                return subprocess.run(cmd + list(options), env=env, capture_output=True)

            path.write_text('<invalid>')
            self.assertNotEqual(run().returncode, 0)
            self.assertFalse(hits.exists())
            self.assertEqual(path.read_text(), '<invalid>')
            path.unlink()
            self.assertEqual(run('--no-reload').returncode, 0)
            self.assertFalse(hits.exists())
            self.assertNotEqual(run().returncode, 0)
            env['RETURN_CODE'] = '0'
            self.assertEqual(run().returncode, 0)
            self.assertEqual(hits.read_text().splitlines(), ['-r', '-r'])


if __name__ == '__main__':
    unittest.main()
