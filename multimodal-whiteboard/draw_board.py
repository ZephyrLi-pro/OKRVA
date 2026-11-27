"""Edit the session's real LibreOffice Draw document through the UNO bridge."""
from datetime import datetime
from itertools import count
from pathlib import Path
from typing import NamedTuple
import uuid
import zipfile
from xml.etree import ElementTree

import uno
import unohelper
from com.sun.star.awt import Point, Size
from com.sun.star.beans import PropertyValue
from com.sun.star.document import XUndoAction


NODE_W, NODE_H = 4300, 1900  # Draw coordinates are hundredths of a millimetre.
PITCH_X, PITCH_Y = 6100, 4400
MARGIN = 1600
SHAPES = "com.sun.star.drawing."
PREFIX = "okrva-"


class NodeStyle(NamedTuple):
    service: str
    width: int
    height: int
    name: str


NODE_STYLES = {
    "rectangle": NodeStyle("RectangleShape", NODE_W, NODE_H, "矩形"),
    "rounded_rectangle": NodeStyle("RectangleShape", NODE_W, NODE_H, "圆角矩形"),
    "ellipse": NodeStyle("EllipseShape", NODE_W, 2400, "椭圆"),
    "circle": NodeStyle("EllipseShape", 3200, 3200, "圆形"),
    "diamond": NodeStyle("CustomShape", 4600, 3000, "菱形"),
}


def node_shape(s, width, height):
    service = s.ShapeType
    if service == SHAPES + "RectangleShape":
        return "rounded_rectangle" if s.CornerRadius else "rectangle"
    if service == SHAPES + "EllipseShape":
        return "circle" if abs(width - height) <= 1 else "ellipse"
    if service == SHAPES + "CustomShape":
        return next((p.Value for p in s.CustomShapeGeometry if p.Name == "Type"), "custom")
    return "other"


def shape_request(command):
    kind = command.get("shape")
    if not isinstance(kind, str) or kind not in NODE_STYLES:
        raise ValueError("请选择矩形、圆角矩形、椭圆、圆形或菱形")
    text = command.get("label")
    return kind, "" if text == "" else label(text)


def ident(role):
    return PREFIX + role + "-" + uuid.uuid4().hex


def prop(name, value):
    return PropertyValue(Name=name, Value=value)


def items(collection):
    return [collection.getByIndex(i) for i in range(collection.getCount())]


def walk(container):
    for shape in items(container):
        yield shape
        if shape.ShapeType == SHAPES + "GroupShape":
            yield from walk(shape)


def role(shape):
    name = shape.Name
    if name.startswith(PREFIX):
        return name[len(PREFIX):].split("-", 1)[0]
    return ""


def bounds(shape):
    pos, size = shape.Position, shape.Size
    return pos.X, pos.Y, size.Width, size.Height


def label(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 64:
        raise ValueError("名称应包含 1 至 64 个字符")
    return value.strip()


class DrawingEdit(unohelper.Base, XUndoAction):
    """Supplement Draw's native undo stack for UNO calls which have no undo action."""

    def __init__(self, title, page, steps):
        self.Title = title
        self.page = page
        self.steps = steps

    def getTitle(self):
        return self.Title

    def run(self, forward):
        shapes = {s.Name: s for s in walk(self.page) if s.Name}
        completed = []
        try:
            for step in (self.steps if forward else reversed(self.steps)):
                step[0 if forward else 1](shapes)
                completed.append(step)
        except Exception:
            for step in reversed(completed):
                step[1 if forward else 0](shapes)
            raise

    def undo(self):
        self.run(False)

    def redo(self):
        self.run(True)


class DrawBoard:
    def __init__(self, desktop, output_directory, context=None):
        self.context = context or uno.getComponentContext()
        self.output_directory = Path(output_directory).expanduser().resolve()
        self.doc = desktop.loadComponentFromURL("private:factory/sdraw", "_blank", 0, ())
        if self.doc is None or not self.doc.supportsService(SHAPES + "DrawingDocument"):
            raise RuntimeError("无法新建 LibreOffice Draw 文档")
        self.session_id = uuid.uuid4().hex
        self.revision = 0
        self.previous = None
        self.path = ""
        page = self.doc.CurrentController.CurrentPage
        page.Width, page.Height = 29400, 21000
        self.doc.Title = "多模态白板 " + self.session_id[:6]
        self.doc.UndoManager.clear()
        self.state()

    def selection(self):
        selected = self.doc.CurrentController.Selection
        if selected is None:
            return []
        if hasattr(selected, "getCount"):
            return items(selected)
        return [selected] if hasattr(selected, "ShapeType") else []

    def state(self):
        page = self.doc.CurrentController.CurrentPage
        selected = self.selection()
        selected_ids = sorted(shape.Name or "unnamed" for shape in selected)
        nodes, edges, groups, extra = [], [], [], []
        for shape in walk(page):
            kind = role(shape)
            name = shape.Name
            if kind == "node":
                x, y, w, h = bounds(shape)
                nodes.append(dict(id=name, label=shape.String, shape=node_shape(shape, w, h),
                                  x=x, y=y, width=w, height=h))
            elif kind == "edge":
                start, end = shape.StartShape, shape.EndShape
                edges.append({"id": name, "from": start.Name if start else None,
                              "to": end.Name if end else None})
            elif kind == "group":
                caption = next((s.String for s in items(shape) if role(s) == "caption"), "")
                groups.append(dict(id=name, label=caption or shape.Title, members=sorted(
                    s.Name for s in items(shape) if role(s) == "node")))
            elif kind != "caption":
                extra.append((name, shape.ShapeType, bounds(shape)))
        result = dict(session_id=self.session_id, selected_ids=selected_ids,
                      nodes=nodes, edges=edges, groups=groups, path=self.path)
        fingerprint = (page.Name, result.copy(), extra)
        if fingerprint != self.previous:
            self.revision += 1
            self.previous = fingerprint
        result["revision"] = self.revision
        return result

    def collection(self, shapes):
        collection = self.context.ServiceManager.createInstanceWithContext(
            SHAPES + "ShapeCollection", self.context)
        for shape in shapes:
            collection.add(shape)
        return collection

    def select_ids(self, ids):
        page = self.doc.CurrentController.CurrentPage
        by_id = {s.Name: s for s in walk(page)}
        if any(key not in by_id for key in ids):
            raise ValueError("所选白板对象已经变化，请重新选择")
        self.doc.CurrentController.select(self.collection([by_id[key] for key in ids]))
        result = self.state()
        if result["selected_ids"] != sorted(ids):
            raise ValueError("Draw 未选中指定对象，请重新选择")
        return result

    def shape_step(self, page, key, subtype, configure):
        def add(shapes):
            shape = self.doc.createInstance(SHAPES + subtype)
            page.add(shape)
            try:
                shape.Name = key
                configure(shape, shapes)
            except Exception:
                page.remove(shape)
                raise
            shapes[key] = shape

        def remove(shapes):
            page.remove(shapes.pop(key))

        return add, remove

    def node_step(self, page, key, text, x, y, kind="rounded_rectangle"):
        style = NODE_STYLES[kind]
        def configure(s, _):
            if kind == "diamond":
                s.createCustomShapeDefaults("diamond")
                s.TextAutoGrowHeight = False
                s.TextAutoGrowWidth = False
            elif style.service == "RectangleShape":
                s.CornerRadius = 220 if kind == "rounded_rectangle" else 0
            s.Position, s.Size = Point(x, y), Size(style.width, style.height)
            s.FillColor, s.LineColor, s.LineWidth = 0xE0F1ED, 0x277369, 48
            s.String = text
            s.CharColor, s.CharHeight, s.CharHeightAsian = 0x193F3A, 14.0, 14.0
            s.TextHorizontalAdjust = uno.Enum(SHAPES + "TextHorizontalAdjust", "CENTER")
            s.TextVerticalAdjust = uno.Enum(SHAPES + "TextVerticalAdjust", "CENTER")
            s.ParaAdjust = uno.Enum("com.sun.star.style.ParagraphAdjust", "CENTER")
            s.TextFitToSize = uno.Enum(SHAPES + "TextFitToSizeType", "AUTOFIT")
        return self.shape_step(page, key, style.service, configure)

    def edge_step(self, page, start, end):
        def configure(s, shapes):
            s.LineWidth, s.LineColor = 65, 0x467D75
            s.LineEndName, s.LineEndWidth = "Arrow", 320
            s.StartShape, s.EndShape = shapes[start], shapes[end]
        return self.shape_step(page, ident("edge"), "ConnectorShape", configure)

    def resize_step(self, page, width, height):
        old_w, old_h = page.Width, page.Height
        def set_size(w, h):
            page.Width, page.Height = w, h
        return (lambda _: set_size(max(width, old_w), max(height, old_h)),
                lambda _: set_size(old_w, old_h))

    def chain(self, page, labels):
        if not isinstance(labels, list) or not 1 <= len(labels) <= 12:
            raise ValueError("每条流程需要 1 至 12 个节点")
        labels = [label(value) for value in labels]
        top = max([MARGIN] + [s.Position.Y + s.Size.Height + MARGIN for s in items(page)])
        ids = [ident("node") for _ in labels]
        steps = [self.resize_step(page, MARGIN * 2 + 3 * PITCH_X + NODE_W,
                                  top + ((len(labels)-1)//4)*PITCH_Y + NODE_H + MARGIN)]
        for i, text in enumerate(labels):
            row, col = divmod(i, 4)
            if row % 2:
                col = 3 - col
            steps.append(self.node_step(page, ids[i], text, MARGIN + col * PITCH_X,
                                        top + row * PITCH_Y))
            if i:
                steps.append(self.edge_step(page, ids[i-1], ids[i]))
        return steps, "已创建" + " → ".join(labels), [ids[-1]]

    def create_shape(self, page, kind, text):
        style = NODE_STYLES[kind]
        occupied = [bounds(s) for s in items(page)]
        columns = max(1, 1 + (page.Width - 2*MARGIN - style.width)//PITCH_X)
        # Drawing coordinates are finite. Once a row falls below all existing
        # objects, its first cell is available and resize_step extends the page.
        for slot in count():
            row, col = divmod(slot, columns)
            x, y = MARGIN + col*PITCH_X, MARGIN + row*PITCH_Y
            if all(x + style.width + 300 <= ox or ox + w + 300 <= x or
                   y + style.height + 300 <= oy or oy + h + 300 <= y
                   for ox, oy, w, h in occupied):
                break
        key = ident("node")
        steps = [self.resize_step(page, x + style.width + MARGIN, y + style.height + MARGIN),
                 self.node_step(page, key, text, x, y, kind)]
        return steps, "已创建" + style.name + ("“" + text + "”" if text else ""), [key]

    def insert(self, page, selected, text, kind="rounded_rectangle"):
        if len(selected) != 1 or role(selected[0]) != "node":
            raise ValueError("请先选中一个流程节点")
        target = selected[0]
        if not any(s == target for s in items(page)):
            raise ValueError("请先在 Draw 中取消节点分组，再插入步骤")
        target_id, new_id = target.Name, ident("node")
        x, y, _, _ = bounds(target)
        steps = []
        style = NODE_STYLES[kind]
        max_x = x + style.width
        # Make room in this lane. Detached drawings and groups retain their positions.
        for s in items(page):
            if role(s) != "node":
                continue
            sx, sy, sw, sh = bounds(s)
            if sx >= x and sy < y + style.height and sy + sh > y:
                key = s.Name
                max_x = max(max_x, sx + PITCH_X + sw)
                steps.append((
                    lambda shapes, k=key, px=sx, py=sy: shapes[k].setPosition(Point(px+PITCH_X,py)),
                    lambda shapes, k=key, px=sx, py=sy: shapes[k].setPosition(Point(px,py))))
        steps.insert(0, self.resize_step(page, max_x + MARGIN, y + style.height + MARGIN))
        steps.append(self.node_step(page, new_id, text, x, y, kind))
        for edge in walk(page):
            if edge.ShapeType == SHAPES + "ConnectorShape" and edge.EndShape == target:
                # Unnamed connectors drawn by the user also follow the inserted node.
                key = edge.Name
                def rewire(shapes, endpoint, edge=edge, key=key):
                    (shapes.get(key, edge) if key else edge).EndShape = shapes[endpoint]
                steps.append((lambda shapes, f=rewire: f(shapes, new_id),
                              lambda shapes, f=rewire: f(shapes, target_id)))
        steps.append(self.edge_step(page, new_id, target_id))
        target_name = "“" + target.String + "”" if target.String else "所选图形"
        inserted_name = style.name + ("“" + text + "”" if text else "")
        return steps, "已在" + target_name + "之前插入" + inserted_name, [new_id]

    def group(self, page, selected, text):
        if len(selected) < 2 or any(role(s) != "node" for s in selected):
            raise ValueError("请先选中至少两个流程节点")
        ids = {s.Name for s in selected}
        if not ids.issubset({s.Name for s in items(page)}):
            raise ValueError("请先在 Draw 中取消原分组，再组合节点")
        group_id, caption_id, frame_id = ident("group"), ident("caption"), ident("frame")
        left = min(s.Position.X for s in selected)
        top = min(s.Position.Y for s in selected)
        right = max(s.Position.X + s.Size.Width for s in selected)
        bottom = max(s.Position.Y + s.Size.Height for s in selected)
        def frame(s, _):
            s.Position = Point(left-280, max(0, top-1280))
            s.Size = Size(right-left+560, bottom-s.Position.Y+280)
            s.FillStyle = uno.Enum(SHAPES + "FillStyle", "NONE")
            s.LineColor, s.LineWidth, s.CornerRadius = 0x78A69E, 30, 210
            s.ZOrder = 0
        def caption(s, _):
            s.Position = Point(left, max(0, top-1100))
            s.Size = Size(max(3800, right-left), 920)
            s.String = text
            s.CharColor, s.CharHeight, s.CharHeightAsian = 0x25665C, 17.0, 17.0
            s.CharWeight, s.CharWeightAsian = 150.0, 150.0
        keys = sorted(ids) + [frame_id, caption_id]
        for edge in items(page):
            if role(edge) == "edge" and edge.StartShape and edge.EndShape:
                if edge.StartShape.Name in ids and edge.EndShape.Name in ids:
                    keys.append(edge.Name)
        def combine(shapes):
            group = page.group(self.collection([shapes[k] for k in keys]))
            try:
                group.Name, group.Title = group_id, text
            except Exception:
                page.ungroup(group)
                raise
            shapes[group_id] = group
        def separate(shapes):
            page.ungroup(shapes.pop(group_id))
        steps = [self.shape_step(page, frame_id, "RectangleShape", frame),
                 self.shape_step(page, caption_id, "TextShape", caption), (combine, separate)]
        return steps, "已将 " + str(len(ids)) + " 个节点组合为“" + text + "”", [group_id]

    def save(self, snapshot):
        self.output_directory.mkdir(parents=True, exist_ok=True)
        if self.doc.hasLocation():
            self.doc.store()
            path = Path(uno.fileUrlToSystemPath(self.doc.URL))
        else:
            tag = datetime.now().strftime("%Y%m%d-%H%M%S")
            path = self.output_directory / ("多模态白板-" + tag + "-" + self.session_id[:8] + ".odg")
            self.doc.storeAsURL(uno.systemPathToFileUrl(str(path)),
                                (prop("FilterName", "draw8"), prop("Overwrite", False)))
        with zipfile.ZipFile(path) as archive:
            if archive.read("mimetype") != b"application/vnd.oasis.opendocument.graphics":
                raise ValueError("保存文件的类型校验失败")
            root = ElementTree.fromstring(archive.read("content.xml"))
        attr = "{urn:oasis:names:tc:opendocument:xmlns:drawing:1.0}name"
        saved_names = {node.get(attr) for node in root.iter() if node.get(attr)}
        ids = {o["id"] for key in ("nodes","edges","groups") for o in snapshot[key]}
        if ids - saved_names:
            raise ValueError("保存文件的图形回读校验失败")
        self.path = str(path)
        return "已保存可编辑 Draw 白板至 " + self.path

    def apply(self, command):
        try:
            state = self.state()
            if not isinstance(command, dict):
                raise ValueError("白板命令格式错误")
            expected = command.get("expected", command)
            fields = ("session_id", "revision", "selected_ids")
            if (not isinstance(expected, dict) or type(expected.get("revision")) is not int
                    or any(expected.get(k) != state[k] for k in fields)):
                raise ValueError("白板或选区已变化，请确认当前选区再说一次")
            op = command.get("op")
            page = self.doc.CurrentController.CurrentPage
            manager = self.doc.UndoManager
            if op == "save":
                message = self.save(state)
            elif op == "undo":
                if not manager.isUndoPossible():
                    raise ValueError("当前白板没有可以撤销的操作")
                title = manager.getCurrentUndoActionTitle()
                manager.undo()
                message = "已撤销" + title
            else:
                if op == "create_chain":
                    steps, message, selected = self.chain(page, command.get("labels"))
                    title = "创建流程"
                elif op == "create_shape":
                    kind, text = shape_request(command)
                    steps, message, selected = self.create_shape(page, kind, text)
                    title = "创建图形"
                elif op == "insert_before":
                    if "shape" in command:
                        kind, text = shape_request(command)
                    else:
                        kind, text = "rounded_rectangle", label(command.get("label"))
                    steps, message, selected = self.insert(page, self.selection(), text, kind)
                    title = "插入节点"
                elif op == "group":
                    steps, message, selected = self.group(page, self.selection(), label(command.get("label")))
                    title = "组合节点"
                else:
                    raise ValueError("未知白板命令")
                edit = DrawingEdit(title, page, steps)
                manager.lock()
                try:
                    edit.redo()
                finally:
                    manager.unlock()
                try:
                    manager.addUndoAction(edit)
                except Exception:
                    manager.lock()
                    try:
                        edit.undo()
                    finally:
                        manager.unlock()
                    raise
                # Selection can fail after grouping on a page whose controller just closed.
                # The document edit is already committed and has its own undo action.
                try:
                    self.select_ids(selected)
                except Exception:
                    pass
            return dict(ok=True, message=message, path=self.path, state=self.state())
        except Exception as error:
            message = str(error) or type(error).__name__
            return dict(ok=False, message=message, error=message)
