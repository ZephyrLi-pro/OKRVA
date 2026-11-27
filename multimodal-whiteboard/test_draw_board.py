"""Run against an isolated, already listening LibreOffice Draw process.

    /usr/bin/python3 test_draw_board.py --pipe isolated_pipe_name
"""
import argparse
import tempfile
import unittest
from pathlib import Path

import uno
from com.sun.star.awt import Point, Size

from draw_board import DrawBoard, NODE_STYLES, items, role, walk


class DrawBoardTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.board = DrawBoard(desktop, self.temp.name, context=context)
        self.addCleanup(self.close, self.board.doc)

    @staticmethod
    def close(doc):
        doc.setModified(False)
        doc.close(True)

    def apply(self, op, **args):
        result = self.board.apply(dict(op=op, expected=self.board.state(), **args))
        self.assertTrue(result["ok"], result)
        return result["state"]

    def test_native_chain_insert_group_undo_save_and_reopen(self):
        chain = self.apply("create_chain", labels=["采集", "识别", "反馈"])
        a, b, c = [node["id"] for node in chain["nodes"]]
        page = self.board.doc.CurrentController.CurrentPage
        middle = next(s for s in items(page) if s.Name == b)
        # Same model operation as a native drag: connectors remain attached.
        middle.Position = Point(middle.Position.X + 420, middle.Position.Y + 150)
        self.assertGreater(self.board.state()["revision"], chain["revision"])
        self.board.select_ids([b])
        changed = self.apply("insert_before", label="降噪")
        new = next(n["id"] for n in changed["nodes"] if n["label"] == "降噪")
        links = lambda s: {(e["from"],e["to"]) for e in s["edges"]}
        self.assertEqual(links(changed), {(a,new),(new,b),(b,c)})
        self.board.select_ids([new,b])
        grouped = self.apply("group", label="语音处理")
        self.assertEqual(grouped["groups"][0]["members"], sorted([new,b]))
        self.assertEqual(grouped["groups"][0]["label"], "语音处理")
        self.assertEqual(links(grouped), links(changed))
        saved = self.apply("save")
        path = Path(saved["path"])
        self.assertTrue(path.is_file())
        # Opening a private copy forces an independent UNO load.
        copy = path.with_name("回读.odg")
        copy.write_bytes(path.read_bytes())
        reopened = desktop.loadComponentFromURL(uno.systemPathToFileUrl(str(copy)), "_blank", 0, ())
        try:
            shapes = list(walk(reopened.DrawPages[0]))
            self.assertEqual({s.String for s in shapes if role(s) == "node"}, {"采集","识别","反馈","降噪"})
            self.assertEqual({(s.StartShape.Name,s.EndShape.Name) for s in shapes if role(s) == "edge"},
                             links(changed))
            self.assertEqual([s.Title for s in shapes if role(s) == "group"], ["语音处理"])
        finally:
            self.close(reopened)
        ungroup = self.apply("undo")
        self.assertEqual(ungroup["groups"], [])
        self.assertEqual(links(ungroup), links(changed))
        uninsert = self.apply("undo")
        self.assertEqual(links(uninsert), {(a,b),(b,c)})
        self.assertEqual(len(uninsert["nodes"]),3)
        self.assertEqual(len(self.apply("undo")["nodes"]),0)
        self.board.doc.UndoManager.redo()
        self.assertEqual(links(self.board.state()), {(a,b),(b,c)})

    def assert_native_node(self, shape, kind, text):
        self.assertEqual(shape.getText().getString(), text)
        style = NODE_STYLES[kind]
        self.assertAlmostEqual(shape.Size.Width, style.width, delta=1)
        self.assertAlmostEqual(shape.Size.Height, style.height, delta=1)
        if kind in ("rectangle", "rounded_rectangle"):
            self.assertEqual(shape.ShapeType, "com.sun.star.drawing.RectangleShape")
            self.assertEqual(shape.CornerRadius > 0, kind == "rounded_rectangle")
        elif kind in ("ellipse", "circle"):
            self.assertEqual(shape.ShapeType, "com.sun.star.drawing.EllipseShape")
            self.assertEqual(abs(shape.Size.Width - shape.Size.Height) <= 1, kind == "circle")
        else:
            self.assertEqual(shape.ShapeType, "com.sun.star.drawing.CustomShape")
            self.assertEqual(next(p.Value for p in shape.CustomShapeGeometry if p.Name == "Type"), "diamond")
        self.assertEqual(shape.TextHorizontalAdjust.value, "CENTER")
        self.assertEqual(shape.TextVerticalAdjust.value, "CENTER")
        if text:
            adjust = shape.createTextCursor().ParaAdjust
            self.assertIn(getattr(adjust, "value", adjust), ("CENTER", 3), (kind, text))

    def test_five_native_shapes_text_placement_and_save_reopen(self):
        page = self.board.doc.CurrentController.CurrentPage
        # An unrelated hand-drawn shape already occupies the first grid cell.
        obstacle = self.board.doc.createInstance("com.sun.star.drawing.RectangleShape")
        obstacle.Position, obstacle.Size = Point(1000, 1000), Size(5500, 3500)
        page.add(obstacle)
        cases = [("rectangle", "传感器"), ("rounded_rectangle", "初步处理"),
                 ("ellipse", "输入"), ("circle", "结束"), ("diamond", "是否通过"),
                 ("diamond", "是否通过"), ("circle", "")]
        expected = {}
        occupied = [(1000,1000,5500,3500)]
        for kind, text in cases:
            state = self.apply("create_shape", shape=kind, label=text)
            key, = state["selected_ids"]
            node = next(n for n in state["nodes"] if n["id"] == key)
            self.assertEqual((node["shape"], node["label"]), (kind, text))
            x, y, w, h = (node[k] for k in ("x", "y", "width", "height"))
            for ox, oy, ow, oh in occupied:
                self.assertTrue(x >= ox+ow or y >= oy+oh or x+w <= ox or y+h <= oy)
            occupied.append((x,y,w,h))
            expected[key] = (kind,text)
            self.assert_native_node(next(s for s in items(page) if s.Name == key), kind, text)
        self.assertEqual(len(expected), len(cases))
        self.assertEqual(len(self.apply("undo")["nodes"]), len(cases)-1)
        self.board.doc.UndoManager.redo()
        path = Path(self.apply("save")["path"])
        copy = path.with_name("形状回读.odg")
        copy.write_bytes(path.read_bytes())
        opened = desktop.loadComponentFromURL(uno.systemPathToFileUrl(str(copy)), "_blank", 0, ())
        try:
            restored = {s.Name:s for s in items(opened.DrawPages[0]) if role(s) == "node"}
            self.assertEqual(set(restored), set(expected))
            for key, (kind,text) in expected.items():
                self.assert_native_node(restored[key], kind, text)
        finally:
            self.close(opened)

    def test_diamond_insert_and_native_undo_preserve_connections(self):
        state = self.apply("create_chain", labels=["起点", "终点"])
        (start, end) = (n["id"] for n in state["nodes"])
        self.board.select_ids([end])
        result = self.apply("insert_before", shape="diamond", label="判断")
        new, = result["selected_ids"]
        self.assertEqual({(e["from"],e["to"]) for e in result["edges"]}, {(start,new),(new,end)})
        self.assertEqual(next(n["shape"] for n in result["nodes"] if n["id"] == new), "diamond")
        undone = self.apply("undo")
        self.assertEqual({(e["from"],e["to"]) for e in undone["edges"]}, {(start,end)})
        self.assertEqual([(n["id"],n["shape"]) for n in undone["nodes"]],
                         [(start,"rounded_rectangle"), (end,"rounded_rectangle")])
        self.board.doc.UndoManager.redo()
        page = self.board.doc.CurrentController.CurrentPage
        self.assert_native_node(next(s for s in items(page) if s.Name == new), "diamond", "判断")

    def test_invalid_shape_is_rejected_before_editing(self):
        untouched = self.board.state()
        for cmd in ({"shape": "star", "label": "星"}, {"shape": "circle", "label": None}):
            result = self.board.apply(dict(op="create_shape", expected=untouched, **cmd))
            self.assertFalse(result["ok"])
            self.assertEqual(untouched, self.board.state())

    def test_stale_selection_and_session(self):
        original = self.board.state()
        changed = self.apply("create_chain", labels=["一","二"])
        res = self.board.apply(dict(op="undo", expected=original))
        self.assertFalse(res["ok"])
        self.assertEqual(self.board.state(), changed)
        res = self.board.apply(dict(op="save", expected=dict(changed, session_id="old")))
        self.assertFalse(res["ok"])
        self.assertEqual(list(Path(self.temp.name).iterdir()), [])
        self.assertFalse(self.board.apply(dict(op="insert_before", label="无上下文"))["ok"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--pipe", required=True)
    args = parser.parse_args()
    local = uno.getComponentContext()
    resolver = local.ServiceManager.createInstanceWithContext("com.sun.star.bridge.UnoUrlResolver", local)
    context = resolver.resolve("uno:pipe,name=" + args.pipe + ";urp;StarOffice.ComponentContext")
    desktop = context.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", context)
    unittest.main(argv=[__file__], verbosity=2)
