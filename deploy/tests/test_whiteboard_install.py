"""Check installation of the whiteboard and desktop gesture support."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'deploy/installer'))
from deployment import Deployment, units_for_device
from recipes import BASE_PACKAGES


class WhiteboardInstallTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name) / '测试 Home'
        self.home.mkdir()
        home_patch = patch('deployment.Path.home', return_value=self.home)
        home_patch.start()
        self.addCleanup(home_patch.stop)
        self.work = self.home / 'work'
        self.runner = Mock()
        self.context = SimpleNamespace(work=self.work, runner=self.runner, repo=REPO,
                                       revision='test', username='test', camera=None)
        self.recipes = Mock()
        self.recipes.stage_source.return_value = REPO
        self.recipes.fetch_source.return_value = self.work / 'mock-source'
        self.installer = Deployment(self.context, self.recipes)

    def test_default_unit_set_and_packages(self):
        units = units_for_device(REPO, self.home, '/dev/video9', self.home / 'demo.pptx', 'wayland-3')
        self.assertIn('okrva-whiteboard.service', units)
        self.assertIn('WAYLAND_DISPLAY=wayland-3', units['ukui-air-gesture.service'])
        self.assertIn('wlrctl', BASE_PACKAGES)

    def test_installs_whiteboard_scripts(self):
        self.work.mkdir()
        (self.work / 'last-build.json').write_text(json.dumps({
            'source_revision': 'test', 'components': ['llama', 'asr', 'tts', 'qt', 'kws', 'gesture', 'kylinbot']}))
        for name in ('smallk/kylin-aiassistant', 'voice/voice-assistant', 'document-reader/kylin-document-reader',
                     'llama/bin/libggml-cpu.so', 'asr/python/spacemit_asr', 'tts/lib/libkylinbot-matcha.so',
                     'kws/kylinbot-kws-gated', 'kws/kylinbot-vad-stream', 'gesture/app/ukui-air-gesture',
                     'cargo/release/kylinbot'):
            artifact = self.work / 'build' / name
            artifact.parent.mkdir(parents=True, exist_ok=True)
            artifact.touch()
        sherpa = self.work / 'sherpa'
        for folder in ('bin', 'lib'):
            (sherpa / folder).mkdir(parents=True)
        (self.work / 'sherpa-location.json').write_text(json.dumps({'path': str(sherpa)}))
        release = self.home / '.local/share/okrva/releases/test'
        release.mkdir(parents=True)
        (release / '.source-installed').touch()
        resources = Mock(assets=self.work / 'assets', models=[])
        with patch('deployment.check_libreoffice', return_value={}), patch('deployment.Resources', return_value=resources), \
             patch('deployment.copy_file'), patch('deployment.FSTS', {}), patch.object(self.installer, 'copy_user') as copy, \
             patch.object(self.installer, 'configure'), patch('deployment.discover_camera', return_value='/dev/video0'):
            self.installer.install()
        destinations = {str(call.args[1].relative_to(self.home)) for call in copy.call_args_list}
        self.assertTrue({'.local/lib/okrva-whiteboard/bridge.py', '.local/lib/okrva-whiteboard/draw_board.py',
                         '.local/bin/okrva-whiteboard'} <= destinations)

    def test_configures_gesture_shortcut_and_whiteboard_launcher(self):
        config = self.home / '.config/labwc/rc.xml'
        config.parent.mkdir(parents=True)
        custom = '<keybind key="W-F8"><action name="Raise"/></keybind>'
        config.write_text(f'<labwc_config><keyboard>{custom}</keyboard></labwc_config>')
        self.context.runtime = self.home / 'runtime'
        self.context.display = 'wayland-3'
        self.runner.run.side_effect = lambda args, label: (
            subprocess.run(args, capture_output=True, check=True)
            if args[0] == '/usr/bin/python3' else None)
        directories = {'DOCUMENTS': self.home / 'Documents', 'DESKTOP': self.home / 'Desktop'}
        with patch('deployment.user_directories', return_value=directories), \
             patch.object(self.installer, 'example_ppt', return_value=self.home / 'demo.pptx'), \
             patch('deployment.shutil.which', return_value='/usr/bin/labwc'):
            self.installer.configure(REPO, '/dev/video0')
            first = config.read_bytes()
            self.installer.configure(REPO, '/dev/video0')
        bindings = ET.fromstring(first).findall('./keyboard/keybind')
        self.assertCountEqual([binding.get('key') for binding in bindings], ['C-A-g', 'W-F8'])
        self.assertIn('desktop_pointer_mode.py toggle', first.decode())
        self.assertEqual(config.read_bytes(), first)
        calls = [call.args[0] for call in self.runner.run.call_args_list]
        self.assertEqual(calls.count(['labwc', '-r']), 1)
        self.assertTrue((self.home / '.local/share/applications/okrva-whiteboard.desktop').is_file())
        self.assertTrue((self.home / '.config/systemd/user/okrva-whiteboard.service').is_file())

    def test_start_enables_gesture_service(self):
        camera = self.home / 'camera-fixture'
        camera.touch()
        self.installer.state['camera'] = str(camera)
        with patch('deployment.check_libreoffice'), patch.object(self.installer, 'audio', return_value=False), \
             patch('deployment.subprocess.run', return_value=subprocess.CompletedProcess([], 1)):
            self.installer.start()
        commands = [call.args[0] for call in self.runner.run.call_args_list]
        self.assertTrue(any(command[:3] == ['systemctl', '--user', 'enable'] and 'ukui-air-gesture.service' in command
                            for command in commands))
        self.assertIn(['systemctl', '--user', 'start', 'ukui-air-gesture.service'], commands)


if __name__ == '__main__':
    unittest.main()
