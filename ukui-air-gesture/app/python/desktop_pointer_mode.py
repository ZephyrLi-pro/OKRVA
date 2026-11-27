"""Select one gesture mode for the current Wayland login."""
import argparse
import fcntl
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import threading


MODE_LABEL = {'mouse': '全局手势鼠标', 'reading': '挥手翻页'}


def active_window():
    """Use the compositor's active window list as a gesture cancellation token."""
    try:
        result = subprocess.run(
            ['wlrctl', 'toplevel', 'list', 'state:active'],
            capture_output=True, text=True, timeout=.25,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0 or result.stderr.strip():
        return None
    return result.stdout.strip()


def notify_mode(mode):
    try:
        subprocess.run(
            ['gdbus', 'call', '--session', '--dest', 'org.freedesktop.Notifications',
             '--object-path', '/org/freedesktop/Notifications',
             '--method', 'org.freedesktop.Notifications.Notify',
             'OKRVA', '0', 'input-mouse', '手势模式', MODE_LABEL[mode], '[]',
             "{'urgency': <byte 0>}", '1600'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5,
        )
    except (OSError, subprocess.SubprocessError):
        pass


class DesktopPointerMode:
    PROBE_SECONDS = .06

    def __init__(self, runtime_dir=None, probe=active_window, *, draw_active=lambda: False):
        runtime = runtime_dir or os.environ.get('XDG_RUNTIME_DIR')
        self.marker = Path(runtime) / 'okrva-gesture-mode' if runtime else None
        display = Path(os.environ.get('WAYLAND_DISPLAY') or 'wayland-0')
        self.endpoint = Path(runtime) / display if runtime else None
        self.probe = probe
        self.draw_active = draw_active
        self.lock = threading.Lock()
        self.next_probe = 0.
        self.window = None

    def session(self):
        if self.endpoint is None:
            return None
        try:
            info = self.endpoint.stat()
        except OSError:
            return None
        if stat.S_ISSOCK(info.st_mode):
            return f'{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}'
        return None

    def selected(self, session):
        if session is None:
            return None
        try:
            with self.marker.open(encoding='ascii') as file:
                saved = file.read(128).strip().split()
        except FileNotFoundError:
            return 'mouse'
        except (OSError, UnicodeError):
            return None
        if len(saved) != 2 or saved[1] not in MODE_LABEL:
            return None
        return saved[1] if saved[0] == session else 'mouse'

    def mode(self):
        return self.selected(self.session())

    def context(self, now):
        with self.lock:
            session = self.session()
            if self.selected(session) != 'mouse':
                self.next_probe = 0.
                self.window = None
                return None
            if now >= self.next_probe:
                window = self.probe()
                self.window = None if window is None else (session, window)
                self.next_probe = now + self.PROBE_SECONDS
            if self.window is None or self.window[0] != session:
                return None
            # The whiteboard can refresh its heartbeat during the Wayland probe.
            return 'draw' if self.draw_active() else 'global'

    def focus_token(self):
        with self.lock:
            return self.window

    def toggle(self):
        """Invert the selected mode once for this Wayland login."""
        return self._change_mode(None, self.session())

    def set_mode(self, mode, session):
        if mode not in MODE_LABEL:
            raise ValueError(f'Unknown gesture mode: {mode}')
        self._change_mode(mode, session)

    def _change_mode(self, mode, session):
        if session is None or self.marker is None:
            raise RuntimeError('未找到当前 Wayland 桌面会话。')
        # The marker inode changes on every atomic replace. A separate, stable
        # lock serializes the keyboard shortcut and the gesture service.
        lock_fd = os.open(self.marker.with_suffix('.lock'), os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(lock_fd, 'r+b') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if self.session() != session:
                raise RuntimeError('Wayland 桌面会话已更改。')
            if mode is None:
                current = self.selected(session)
                if current is None:
                    raise RuntimeError('无法读取当前手势模式。')
                mode = 'reading' if current == 'mouse' else 'mouse'
            fd, filename = tempfile.mkstemp(dir=self.marker.parent, prefix='.okrva-gesture-mode.')
            pending = Path(filename)
            try:
                with os.fdopen(fd, 'w', encoding='ascii') as file:
                    file.write(f'{session} {mode}\n')
                if self.session() != session:
                    raise RuntimeError('Wayland 桌面会话已更改。')
                pending.replace(self.marker)
            finally:
                pending.unlink(missing_ok=True)
        return mode


def main():
    parser = argparse.ArgumentParser(description='切换全局手势鼠标与挥手翻页')
    parser.add_argument('action', choices=('toggle', 'mouse', 'reading', 'status', 'on', 'off'))
    action = parser.parse_args().action
    selector = DesktopPointerMode()
    if action == 'status':
        session = selector.session()
        if session is None:
            parser.exit(1, '未找到当前 Wayland 桌面会话。\n')
        print(MODE_LABEL.get(selector.selected(session), '手势模式不可用'))
        return
    try:
        if action == 'toggle':
            mode = selector.toggle()
        else:
            mode = {'on': 'mouse', 'off': 'reading'}.get(action, action)
            selector.set_mode(mode, selector.session())
    except (OSError, RuntimeError) as error:
        parser.exit(1, f'无法切换手势模式: {error}\n')
    print(MODE_LABEL[mode])
    notify_mode(mode)


if __name__ == '__main__':
    main()
