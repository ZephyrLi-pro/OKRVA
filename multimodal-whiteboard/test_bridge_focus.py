"""Run offline with /usr/bin/python3 test_bridge_focus.py (no GUI or UNO needed)."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch


def load_bridge():
    # Exercise the actual bridge methods without connecting to a user's bus.
    names = ("dbus", "dbus.service", "dbus.mainloop", "dbus.mainloop.glib",
             "gi", "gi.repository", "uno", "unohelper", "com.sun.star.util", "draw_board")
    modules = {name: ModuleType(name) for name in names}
    service = modules["dbus.service"]
    service.Object = object
    service.method = lambda *args, **kw: lambda fn: fn
    modules["dbus"].service = service
    modules["dbus.mainloop.glib"].DBusGMainLoop = object
    modules["gi.repository"].GLib = object
    modules["unohelper"].Base = type("ComponentBase", (), {})
    modules["com.sun.star.util"].XCloseListener = type("XCloseListener", (), {})
    modules["draw_board"].DrawBoard = object
    spec = importlib.util.spec_from_file_location("tested_bridge", Path(__file__).with_name("bridge.py"))
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules), patch.dict(os.environ, XDG_RUNTIME_DIR="/tmp"):
        spec.loader.exec_module(module)
    return module


bridge_module = load_bridge()
DRAW = "libreoffice-draw: 白板 001"
ASSISTANT = "voice-assistant: 语音聊天 — 小K"
OTHER = "qterminal: 终端"


class FakeBoard:
    def __init__(self):
        self.raw = dict(session_id="s1", revision=3, selected_ids=["a"],
                        nodes=[{"id": "a"}, {"id": "b"}], edges=[], groups=[], path="")
        self.doc = SimpleNamespace(CurrentController=SimpleNamespace(Frame=SimpleNamespace(Title="白板 001")))
        self.calls = []
        self.at_apply = None

    def state(self):
        return copy.deepcopy(self.raw)

    def select_ids(self, ids):
        self.raw["selected_ids"] = sorted(ids)
        self.raw["revision"] += 1
        return self.state()

    def apply(self, cmd):
        if self.at_apply:
            self.at_apply()
        expected = cmd.get("expected", cmd)
        if bridge_module.selection_token(expected) != bridge_module.selection_token(self.raw):
            return {"ok": False, "error": "stale native selection"}
        self.calls.append(copy.deepcopy(cmd))
        self.raw["revision"] += 1
        return {"ok": True, "message": "已执行", "state": self.state()}


class BridgeFocusTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.marker = Path(temp.name)/"marker"
        self.start_patch(patch.object(bridge_module, "MARKER", self.marker))
        self.now = 10.
        self.windows = [DRAW]
        self.start_patch(patch.object(bridge_module.time, "monotonic", side_effect=lambda: self.now))
        self.start_patch(patch.object(bridge_module.subprocess, "run",
                                      side_effect=lambda *a, **k: SimpleNamespace(stdout="\n".join(self.windows))))
        self.board = FakeBoard()
        self.bridge = bridge_module.Bridge.__new__(bridge_module.Bridge)
        self.bridge.board = self.board
        self.bridge.focus = bridge_module.VoiceFocus()
        self.bridge.title = self.bridge.app_id = ""
        self.bridge.remembered = None
        self.raised = []
        self.bridge.Raise = lambda: self.raised.append(True)

    def start_patch(self, p):
        p.start()
        self.addCleanup(p.stop)

    def focus(self, *windows, dt=.15):
        self.windows = list(windows)
        self.now += dt
        self.bridge.observe()

    def state(self):
        return json.loads(self.bridge.GetState())

    def apply(self, state, op="insert_before"):
        token = {k: state[k] for k in ("session_id", "revision", "selected_ids")}
        return json.loads(self.bridge.Apply(json.dumps(dict(token, op=op, label="步骤"))))

    def test_precise_raise_uses_only_the_compositor(self):
        self.focus(DRAW)
        self.board.doc = None  # Any UNO frame access would fail.
        with patch.object(bridge_module.subprocess, "run") as run:
            result = json.loads(bridge_module.Bridge.Raise(self.bridge))
        self.assertTrue(result["ok"], result)
        run.assert_called_once_with(["wlrctl", "toplevel", "focus",
                                     "app_id:libreoffice-draw", "title:白板 001"],
                                    timeout=1, capture_output=True, check=True)

    def test_failed_precise_raise_never_falls_back_to_uno(self):
        self.focus(DRAW)
        self.board.doc = None
        timeout = bridge_module.subprocess.TimeoutExpired("wlrctl", 1)
        with patch.object(bridge_module.subprocess, "run", side_effect=timeout):
            result = json.loads(bridge_module.Bridge.Raise(self.bridge))
        self.assertFalse(result["ok"])
        self.assertIn("wlrctl", result["error"])

    def test_known_foreign_foreground_never_probes_the_uno_frame(self):
        self.focus(DRAW)
        self.board.doc = None
        self.focus(ASSISTANT)
        self.focus(ASSISTANT)
        self.assertTrue(self.state()["voice_active"])
        self.focus(OTHER)
        self.assertFalse(self.state()["voice_active"])
        self.assertFalse(self.marker.exists())

    def test_document_closure_exits_once_without_a_frame_poll(self):
        scheduled = []
        quit_loop = lambda: None
        listener = bridge_module.DocumentLifetime(SimpleNamespace(quit=quit_loop))
        with patch.object(bridge_module, "GLib", SimpleNamespace(idle_add=scheduled.append)):
            listener.notifyClosing(None)
            listener.disposing(None)
        self.assertEqual(scheduled, [quit_loop])

    def test_override_creates_a_distinct_repeatable_profile_and_pipe(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, XDG_STATE_HOME=tmp):
            with patch.dict(os.environ, OKRVA_DRAW_PROFILE=""):
                default_profile, default_pipe = bridge_module.draw_endpoint()
            self.assertEqual(default_pipe, "okrva_draw_" + str(os.getuid()))
            self.assertEqual(default_profile, Path(tmp)/"okrva-whiteboard/lo-profile")
            with patch.dict(os.environ, OKRVA_DRAW_PROFILE=tmp + "/other/../test-one"):
                profile_a, pipe_a = bridge_module.draw_endpoint()
            with patch.dict(os.environ, OKRVA_DRAW_PROFILE=tmp + "/test-one"):
                self.assertEqual(bridge_module.draw_endpoint(), (profile_a, pipe_a))
            with patch.dict(os.environ, OKRVA_DRAW_PROFILE=tmp + "/test-two"):
                _, pipe_b = bridge_module.draw_endpoint()
            self.assertEqual(len({default_pipe, pipe_a, pipe_b}), 3)
            self.assertFalse(profile_a.exists())  # Computing a name never opens a profile.

    def test_short_empty_handoff_keeps_selection_and_consumes_once(self):
        original = self.state()
        self.assertTrue(self.marker.is_file())
        self.focus()
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.state()["voice_active"])
        self.focus(ASSISTANT, dt=.4)
        self.assertTrue(self.state()["voice_active"])
        self.assertFalse(self.marker.exists())
        self.focus(ASSISTANT, dt=43.)
        done = self.apply(original)
        self.assertTrue(done["ok"], done)
        self.assertEqual(self.board.calls[0]["selected_ids"], ["a"])
        self.assertEqual(self.raised, [True])
        self.assertFalse(self.apply(self.state())["ok"])
        self.assertEqual(len(self.board.calls), 1)

    def test_assistant_polling_never_extends_deadline(self):
        self.state()
        self.focus(ASSISTANT)
        request = self.state()
        self.focus(ASSISTANT, dt=50)
        self.assertTrue(self.state()["voice_active"])
        self.focus(ASSISTANT, dt=26)
        self.assertFalse(self.apply(request)["ok"])
        self.assertFalse(self.state()["voice_active"])

    def test_unknown_focus_cannot_execute_or_recover_after_long_gap(self):
        original = self.state()
        self.focus()
        self.assertFalse(self.apply(original)["ok"])
        self.focus(ASSISTANT, dt=2.1)
        self.assertFalse(self.state()["voice_active"])
        self.assertFalse(self.apply(original)["ok"])

    def test_other_app_another_draw_and_ambiguous_focus_revoke_pending_turn(self):
        for windows in ([OTHER], ["libreoffice-draw: 另一文档"], [DRAW, ASSISTANT]):
            with self.subTest(windows=windows):
                self.focus(DRAW)
                request = self.state()
                self.focus(*windows)
                self.focus(ASSISTANT)
                self.assertFalse(self.apply(request)["ok"])
                self.focus(DRAW)
                self.assertFalse(self.apply(request)["ok"])
                current = self.state()
                self.assertTrue(self.apply(current)["ok"])
        self.assertEqual(len(self.board.calls), 3)

    def test_native_selection_revision_or_session_change_cancels_handoff(self):
        for field, change in (("selected_ids", ["b"]), ("revision", 90), ("session_id", "new")):
            with self.subTest(field=field):
                self.focus(DRAW)
                self.focus(ASSISTANT)
                request = self.state()
                self.board.raw[field] = change
                self.assertFalse(self.apply(request)["ok"])
                self.assertFalse(self.state()["voice_active"])
        self.assertEqual(self.board.calls, [])

    def test_real_revision_rechecked_during_model_edit(self):
        request = self.state()
        self.board.at_apply = lambda: self.board.select_ids(["b"])
        self.assertFalse(self.apply(request)["ok"])
        self.assertEqual(self.board.calls, [])

    def test_native_guard_is_always_built_from_verified_public_state(self):
        request = self.state()
        cmd = dict(op="save", expected={"session_id": "s1", "revision": 4, "selected_ids": ["b"]},
                   **{k: request[k] for k in ("session_id", "revision", "selected_ids")})
        self.board.at_apply = lambda: self.board.select_ids(["b"])
        result = json.loads(self.bridge.Apply(json.dumps(cmd)))
        self.assertFalse(result["ok"])
        self.assertEqual(self.board.calls, [])

    def test_assistant_cannot_start_from_foreign_focus(self):
        self.focus(OTHER)
        self.focus(ASSISTANT)
        self.assertFalse(self.state()["voice_active"])
        self.assertFalse(self.marker.exists())

    def test_remember_then_group_uses_guarded_combined_selection(self):
        self.state()
        self.focus(ASSISTANT)
        self.assertTrue(self.apply(self.state(), "remember")["ok"])
        self.focus(DRAW)
        self.board.select_ids(["b"])
        self.focus(ASSISTANT)
        combined = self.state()
        self.assertEqual(combined["selected_ids"], ["a", "b"])
        result = self.apply(combined, "group")
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.board.calls[-1]["selected_ids"], ["a", "b"])
        self.assertGreaterEqual(result["state"]["revision"], combined["revision"])


if __name__ == "__main__":
    unittest.main()
