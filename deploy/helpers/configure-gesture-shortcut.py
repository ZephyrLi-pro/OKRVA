#!/usr/bin/env python3
"""Add the gesture mouse toggle to the current user's labwc configuration."""
import argparse
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile
from xml.etree import ElementTree as ET
from xml.parsers import expat

COMMAND = '/usr/bin/python3 /usr/local/share/ukui-air-gesture/python/desktop_pointer_mode.py toggle'
EMPTY_CONFIG = b'<?xml version="1.0"?>\n<labwc_config>\n</labwc_config>\n'


def children(node, name):
    return [item for item in node if item.tag.rsplit(':', 1)[-1].lower() == name]


def field(node, name):
    for key, value in node.attrib.items():
        if key.lower() == name:
            return value.strip()
    return next(((item.text or '').strip() for item in children(node, name)), '')


def is_shortcut(binding):
    tokens = field(binding, 'key').lower().split('-')
    aliases = {'ctrl': 'c', 'control': 'c', 'alt': 'a', 'mod1': 'a'}
    return {aliases.get(token, token) for token in tokens} == {'c', 'a', 'g'}


def is_toggle(binding):
    actions = children(binding, 'action')
    if len(actions) != 1 or field(actions[0], 'name').lower() != 'execute':
        return False
    try:
        return shlex.split(field(actions[0], 'command')) == COMMAND.split()
    except ValueError:
        return False


def merged(data):
    # Expat supplies byte offsets. Splice the one new entry without serializing
    # comments, namespaces, string quoting, or the rest of the user's rc.xml.
    tree = ET.TreeBuilder()
    offsets = {}
    parser = expat.ParserCreate()

    def start(name, attrs):
        node = tree.start(name, attrs)
        offsets[node] = parser.CurrentByteIndex

    parser.StartElementHandler = start
    parser.EndElementHandler = tree.end
    parser.CharacterDataHandler = tree.data
    parser.Parse(data, True)
    root = tree.close()
    if root.tag.rsplit(':', 1)[-1] not in ('labwc_config', 'openbox_config'):
        raise ValueError('Expected a labwc_config or openbox_config root element')

    keyboards = children(root, 'keyboard')
    bindings = [binding for keyboard in keyboards for binding in children(keyboard, 'keybind')]
    matches = [binding for binding in bindings if is_shortcut(binding)]
    if matches:
        if len(matches) == 1 and is_toggle(matches[0]):
            return data
        raise ValueError('Ctrl+Alt+G already has a different or duplicate binding')

    parent = keyboards[0] if keyboards else root
    pos = offsets[parent]
    opening = re.match(rb"""<(?:[^>'"]+|'[^']*'|"[^"]*")*>""", data[pos:])
    if not opening:
        raise ValueError('Cannot insert a shortcut in this XML encoding')
    end = pos + opening.end()
    indent = re.match(rb'[ \t]*', data[data.rfind(b'\n', 0, pos) + 1:pos]).group()
    newline = b'\r\n' if b'\r\n' in data else b'\n'
    # Match indentation of the first existing child, where possible.
    step = b'  '
    if len(parent):
        first = offsets[parent[0]]
        line = data[data.rfind(b'\n', 0, first) + 1:first]
        if re.fullmatch(rb'[ \t]+', line) and line.startswith(indent) and len(line) > len(indent):
            step = line[len(indent):]
    prefix = parent.tag.rpartition(':')[0]
    prefix = (prefix + ':') if prefix else ''
    level = 1 if keyboards else 2
    lines = []
    if not keyboards:
        lines.append((1, f'<{prefix}keyboard>'))
    if not bindings and not any(children(keyboard, 'default') for keyboard in keyboards):
        lines.append((level, f'<{prefix}default/>'))
    lines.extend([(level, f'<{prefix}keybind key="C-A-g">'),
                  (level + 1, f'<{prefix}action name="Execute" command="{COMMAND}"/>'),
                  (level, f'</{prefix}keybind>')])
    if not keyboards:
        lines.append((1, f'</{prefix}keyboard>'))
    added = b''.join(newline + indent + step * depth + tag.encode() for depth, tag in lines)
    if data[end - 2:end] == b'/>':
        return (data[:end - 2] + b'>' + added + newline + indent
                + b'</' + parent.tag.encode() + b'>' + data[end:])
    if not data[end:].startswith((b'\n', b'\r')):
        added += newline + indent
    return data[:end] + added + data[end:]


def configure(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f'{path} is a symbolic link. Specify its intended per-user target with --config')
    try:
        original = path.read_bytes()
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        original, mode = None, 0o600
    updated = merged(EMPTY_CONFIG if original is None else original)
    if updated == original:
        return False
    if merged(updated) != updated:
        raise ValueError('Generated configuration did not validate')
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.rc.xml.', delete=False) as output:
        pending = Path(output.name)
    try:
        pending.write_bytes(updated)
        pending.chmod(mode)
        current = path.read_bytes() if path.exists() else None
        if current != original:
            raise ValueError(f'{path} changed during configuration. Run the helper again')
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)
    return True


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    default_dir = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
    cli.add_argument('--config', type=Path, default=default_dir / 'labwc/rc.xml',
                     help='labwc rc.xml for the current desktop user')
    cli.add_argument('--no-reload', action='store_true', help='only update the configuration on disk')
    args = cli.parse_args()
    try:
        changed = configure(args.config)
    except (OSError, ValueError, expat.ExpatError) as error:
        print(error, file=sys.stderr)
        return 1
    print(f'Ctrl+Alt+G {"configured" if changed else "already configured"} in {args.config}', flush=True)
    if not args.no_reload:
        try:
            subprocess.run(['labwc', '-r'], check=True)
        except (OSError, subprocess.CalledProcessError) as error:
            print(f'Configuration is ready. Reload failed: {error}', file=sys.stderr)
            return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
