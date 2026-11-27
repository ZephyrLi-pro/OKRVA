#!/usr/bin/python3
"""Expose one native Draw document to the local voice and gesture clients."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

import dbus
import dbus.service
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib
import uno
import unohelper
from com.sun.star.util import XCloseListener

from draw_board import DrawBoard


BUS = "org.okrva.Whiteboard"
OBJECT = "/org/okrva/Whiteboard"
RUNTIME = Path(os.environ["XDG_RUNTIME_DIR"])
MARKER = RUNTIME / "okrva-whiteboard-active"
DRAW_IDS = {"libreoffice-draw", "libreoffice-startcenter", "soffice"}
ASSISTANT_IDS = {"voice-assistant", "kylin-aiassistant", "org.ukui.voice_assistant"}


class VoiceFocus:
    """One bounded Draw-to-assistant handoff, independent of pointer focus."""

    EMPTY_GAP = 2.0
    HANDOFF_SECONDS = 75.0

    def __init__(self):
        self.kind = "unknown"
        self.eligible = False
        self.last_known = -float("inf")
        self.deadline = None
        self.anchor = None
        self.generation = 0

    @property
    def active(self):
        return self.eligible and self.kind in ("draw", "assistant")

    def revoke(self):
        if self.eligible:
            self.generation += 1
        self.eligible = False
        self.deadline = None
        self.anchor = None

    def update(self, kind, now):
        """Return True once, when the native selection needs to be captured."""
        if self.kind == "unknown" and now - self.last_known > self.EMPTY_GAP:
            self.revoke()
        if self.deadline is not None and now >= self.deadline:
            self.revoke()
        capture = False
        if kind == "draw":
            if self.deadline is not None:
                self.revoke()  # An unfinished assistant turn cannot target the refocused board.
            self.eligible = True
        elif kind == "assistant":
            if self.eligible and self.deadline is None:
                if now - self.last_known <= self.EMPTY_GAP:
                    self.deadline = now + self.HANDOFF_SECONDS
                    capture = True
                else:
                    self.revoke()
        elif kind == "other" or now - self.last_known > self.EMPTY_GAP:
            self.revoke()
        if kind != "unknown":
            self.last_known = now
        self.kind = kind
        return capture


def selection_token(state):
    return state["session_id"], state["revision"], tuple(state["selected_ids"])


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def desktop_directory():
    result = subprocess.run(["xdg-user-dir", "DESKTOP"], capture_output=True, text=True, check=True)
    directory = Path(result.stdout.strip())
    if not directory.is_absolute() or not directory.is_dir():
        raise RuntimeError("请先配置桌面目录")
    return directory


def draw_endpoint():
    state_home = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
    default = (state_home / "okrva-whiteboard/lo-profile").resolve()
    override = os.environ.get("OKRVA_DRAW_PROFILE")
    profile = Path(override).expanduser().resolve() if override else default
    pipe = "okrva_draw_" + str(os.getuid())
    if profile != default:
        digest = hashlib.sha256(os.fsencode(profile)).hexdigest()[:16]
        pipe += "_" + digest
    return profile, pipe


def connect_draw():
    ctx = uno.getComponentContext()
    resolver = ctx.ServiceManager.createInstanceWithContext("com.sun.star.bridge.UnoUrlResolver", ctx)
    profile, pipe = draw_endpoint()
    address = "pipe,name=" + pipe + ";urp;"
    profile.parent.mkdir(parents=True, exist_ok=True)
    process = None
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            remote = resolver.resolve("uno:" + address + "StarOffice.ComponentContext")
            return remote.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", remote), remote
        except uno.getClass("com.sun.star.connection.NoConnectException"):
            if process is None:
                process = subprocess.Popen([
                    "/usr/bin/libreoffice", "-env:UserInstallation=" + profile.as_uri(),
                    "--accept=" + address + "StarOffice.ServiceManager",
                    "--nodefault", "--nologo", "--norestore", "--nofirststartwizard",
                ])
            time.sleep(.25)
    raise RuntimeError("LibreOffice Draw 启动超时")


class DocumentLifetime(unohelper.Base, XCloseListener):
    def __init__(self, loop):
        self.loop = loop

    def queryClosing(self, _event, _ownership):
        pass

    def notifyClosing(self, event):
        self.disposing(event)

    def disposing(self, _event):
        if self.loop is not None:
            GLib.idle_add(self.loop.quit)
            self.loop = None


class Bridge(dbus.service.Object):
    def __init__(self, bus, board, loop):
        super().__init__(bus, OBJECT)
        self.board = board
        self.loop = loop
        self.remembered = None
        self.focus = VoiceFocus()
        self.title = ""
        self.app_id = ""
        self.lifetime = DocumentLifetime(loop)
        self.board.doc.addCloseListener(self.lifetime)
        GLib.timeout_add(200, self.observe)

    def observe(self):
        try:
            output = subprocess.run(
                ["wlrctl", "toplevel", "list", "state:active"],
                timeout=.45, capture_output=True, text=True, check=True,
            ).stdout.splitlines()
        except (OSError, subprocess.SubprocessError):
            output = []
        active = [line.partition(": ") for line in output]
        current = [(app, title) for app, sep, title in active if sep]
        # A live Draw drag can block UNO until the button is released. Query
        # the compositor first so the drag never waits on its own focus marker.
        draw_candidate = len(current) == 1 and current[0][0] in DRAW_IDS
        exact_cached = draw_candidate and self.title and current[0][1] == self.title
        if not exact_cached:
            MARKER.unlink(missing_ok=True)
        # The compositor already identified a foreign foreground window. Its type
        # cannot depend on Draw's title. Document disposal is reported separately.
        if not self.title or (draw_candidate and not exact_cached):
            try:
                frame = self.board.doc.CurrentController.Frame
                self.title = frame.Title or frame.ContainerWindow.getAccessibleContext().getAccessibleName()
            except Exception:
                self.focus.revoke()
                self.loop.quit()
                return False
        if len(current) == 1 and current[0][0] in DRAW_IDS and current[0][1] == self.title:
            kind = "draw"
            self.app_id = current[0][0]
        elif len(current) == 1 and current[0][0] in ASSISTANT_IDS:
            kind = "assistant"
        else:
            kind = "other" if current else "unknown"
        capture = self.focus.update(kind, time.monotonic())
        if kind == "other" or (kind == "unknown" and not self.focus.eligible):
            self.remembered = None
        if capture:
            try:
                self.focus.anchor = selection_token(self.board.state())
            except Exception:
                self.focus.revoke()
        if kind == "draw":
            temp = MARKER.with_suffix(".tmp")
            temp.write_text(str(time.monotonic()), encoding="ascii")
            temp.replace(MARKER)
        else:
            MARKER.unlink(missing_ok=True)
        return True

    def state(self, raw):
        if self.focus.anchor is not None and selection_token(raw) != self.focus.anchor:
            self.focus.revoke()
        state = dict(raw)
        # The existing client echoes the public revision. Include focus revocations
        # so a planned command cannot cross another app and then re-enter this board.
        state["revision"] += self.focus.generation
        node_ids = {item["id"] for item in state["nodes"]}
        if self.remembered not in node_ids:
            self.remembered = None
        if self.remembered:
            state["selected_ids"] = list(dict.fromkeys([self.remembered, *state["selected_ids"]]))
        state["voice_active"] = self.focus.active
        return state

    @dbus.service.method(BUS, in_signature="", out_signature="s")
    def GetState(self):
        self.observe()
        return encode(self.state(self.board.state()))

    @dbus.service.method(BUS, in_signature="", out_signature="s")
    def Raise(self):
        try:
            if self.title and self.app_id:
                subprocess.run(["wlrctl", "toplevel", "focus", "app_id:" + self.app_id,
                                "title:" + self.title], timeout=1, capture_output=True, check=True)
            else:
                # Before the compositor has exposed the new window there is no
                # exact app/title pair. The frame belongs to this new document.
                frame = self.board.doc.CurrentController.Frame
                frame.activate()
                frame.ContainerWindow.toFront()
            return encode({"ok": True})
        except Exception as error:
            return encode({"ok": False, "error": str(error)})

    @dbus.service.method(BUS, in_signature="s", out_signature="s")
    def Apply(self, payload):
        try:
            cmd = json.loads(payload)
            raw = self.board.state()
            self.observe()
            state = self.state(raw)
            if not state["voice_active"]:
                raise ValueError("请先切回白板，再发出编辑指令")
            if (type(cmd.get("revision")) is not int or
                    any(cmd.get(k) != state[k] for k in ("session_id", "revision", "selected_ids"))):
                raise ValueError("白板内容或选中对象已改变，请重新发出指令")
            handoff = self.focus.kind == "assistant"
            if handoff:
                self.focus.revoke()  # The assistant can issue only one edit for this visit.
            if cmd["op"] == "remember":
                if (len(raw["selected_ids"]) != 1 or raw["selected_ids"][0]
                        not in {node["id"] for node in raw["nodes"]}):
                    raise ValueError("请先选择一个节点")
                if selection_token(self.board.state()) != selection_token(raw):
                    raise ValueError("选中对象已改变，请重新选择")
                self.remembered = raw["selected_ids"][0]
                result = {"ok": True, "message": "已记住这个节点，请再选择另一个节点", "state": raw}
            else:
                if cmd["op"] == "group" and self.remembered:
                    if len(state["selected_ids"]) < 2:
                        raise ValueError("请再选择一个不同的节点")
                    if selection_token(self.board.state()) != selection_token(raw):
                        raise ValueError("选中对象已改变，请重新选择")
                    combined = self.board.select_ids(state["selected_ids"])
                    if any(combined[k] != raw[k] for k in ("session_id", "nodes", "edges", "groups", "path")):
                        raise ValueError("白板内容已改变，请重新选择")
                    raw = combined
                elif cmd["op"] == "insert_before" and len(state["selected_ids"]) != 1:
                    raise ValueError("请先明确选择一个插入位置")
                # Compare again in DrawBoard.apply using the guarded native revision.
                # Only the explicit group-selection operation may substitute a new one.
                cmd["expected"] = {k: raw[k] for k in ("session_id", "revision", "selected_ids")}
                result = self.board.apply(cmd)
                if result["ok"]:
                    self.remembered = None
            if result["ok"]:
                result["state"] = self.state(result["state"])
                if handoff:
                    self.observe()
                    if self.focus.kind == "assistant":
                        self.Raise()
            return encode(result)
        except Exception as error:
            return encode({"ok": False, "error": str(error)})


def main():
    DBusGMainLoop(set_as_default=True)
    db = dbus.SessionBus()
    loop = GLib.MainLoop()
    desktop, context = connect_draw()
    board = DrawBoard(desktop, desktop_directory(), context=context)
    bridge = Bridge(db, board, loop)
    name = dbus.service.BusName(BUS, bus=db, do_not_queue=True)
    try:
        loop.run()
    finally:
        MARKER.unlink(missing_ok=True)
        bridge.remove_from_connection()


if __name__ == "__main__":
    main()
