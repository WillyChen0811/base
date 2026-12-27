"""报告附表原表的存法：把 Word 里的附表读成 JSON，写回时内容与格式不变。

一张附表存成::

    {"label": "表4.1.2-1", "section": "perf", "order": 3,
     "lead":  [段落…],            # 表题（连同表题与表格之间的段落）
     "table": {"grid": [列宽…], "format": 0,
               "rows": [{"format": 1, "cells": [
                   {"span": 2, "merge": "restart", "format": 2, "content": [段落或内嵌表…]}]}]},
     "after": [空段…],            # 表格后面的空段
     "formats": […], "styles": {…}, "numbering": {…}}

段落是 ``{"format": 3, "runs": [{"format": 4, "text": "…"}]}``，格里几段就存几段，
不判断哪一行是表头、哪一行是记录。``format`` 是 ``formats`` 里的序号，同样的格式只存
一份；一份格式是一串字段，如 ``["jc", {"val": "center"}]``。换行、制表位、图片、公式
这些不是文字的内容写在 ``parts`` 里，同样是字段的形状。

跟着文档走、换一份文档就没意义的编号都不存：图片与嵌入图表记成 ``#序号``，指向另存的
文件；样式记名称和定义（没写样式的用文档默认样式，记在空名称下）；自动编号记定义。写回时由目标文档重新分配。

这里只管读。认附表、对需求在 ``shared.parsers.appendix_reader``，写回在
``filecore.perf.original``。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import zipfile
from typing import Any, Dict, List, Optional

from docx.opc.packuri import PackURI
from docx.opc.part import Part

NS = {
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "wp": "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "pic": "http://schemas.openxmlformats.org/drawingml/2006/picture",
    "c": "http://schemas.openxmlformats.org/drawingml/2006/chart",
    "m": "http://schemas.openxmlformats.org/officeDocument/2006/math",
    "mc": "http://schemas.openxmlformats.org/markup-compatibility/2006",
    "v": "urn:schemas-microsoft-com:vml",
    "o": "urn:schemas-microsoft-com:office:office",
    "w10": "urn:schemas-microsoft-com:office:word",
    "w14": "http://schemas.microsoft.com/office/word/2010/wordml",
    "w15": "http://schemas.microsoft.com/office/word/2012/wordml",
    "wp14": "http://schemas.microsoft.com/office/word/2010/wordprocessingDrawing",
    "wps": "http://schemas.microsoft.com/office/word/2010/wordprocessingShape",
    "wpg": "http://schemas.microsoft.com/office/word/2010/wordprocessingGroup",
    "wpc": "http://schemas.microsoft.com/office/word/2010/wordprocessingCanvas",
    "a14": "http://schemas.microsoft.com/office/drawing/2010/main",
}
PREFIX = {uri: prefix for prefix, uri in NS.items()}
W = "{%s}" % NS["w"]
_R = "{%s}" % NS["r"]
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"

# 编辑过程留下的标记，不显示，也不属于内容
_TRACES = {W + name for name in (
    "proofErr", "bookmarkStart", "bookmarkEnd", "permStart", "permEnd", "lastRenderedPageBreak",
    "commentRangeStart", "commentRangeEnd", "commentReference")}
_REVISED = {W + name for name in ("rPrChange", "pPrChange", "tcPrChange", "tblPrChange", "trPrChange",
                                  "tblGridChange", "tblPrExChange", "sectPrChange", "del", "moveFrom")}
_UNWRAP = {W + name for name in ("ins", "moveTo", "smartTag")}
STYLE_REFS = {W + "pStyle": "paragraph", W + "rStyle": "character", W + "tblStyle": "table"}
_STYLE_PARTS = ("pPr", "rPr", "tblPr", "trPr", "tcPr", "tblStylePr")
LIST_IDENTITY = (W + "nsid", W + "tmpl")
_CELL_PLACE = (W + "tcW", W + "gridSpan", W + "vMerge")


class Unsupported(ValueError):
    """引用了文档外面的东西，存不下来。"""


def _short(name: str) -> str:
    if not name.startswith("{"):
        return name
    uri, local = name[1:].split("}")
    prefix = PREFIX.get(uri)
    return name if prefix is None else local if prefix == "w" else f"{prefix}:{local}"


def full_name(name: str) -> str:
    """短名还原成带命名空间的名字；``@`` 开头的属性本来就没有命名空间。"""
    if name.startswith("{"):
        return name
    if name.startswith("@"):
        return name[1:]
    prefix, _, local = name.rpartition(":")
    return "{%s}%s" % (NS[prefix or "w"], local)


def _attribute(name: str) -> str:
    return _short(name) if name.startswith("{") else "@" + name


def _volatile(name: str) -> bool:
    local = name.rsplit("}", 1)[-1]
    return local.startswith("rsid") or local in ("paraId", "textId", "anchorId", "editId")


# ------------------------------------------------------------------ 读

class LayoutReader:
    """从一份文档里读附表。同一份报告的各张附表共用一个，图片等文件只收一遍。"""

    def __init__(self, doc):
        self.doc = doc
        self.files: List[Dict[str, Any]] = []
        self.notes: set = set()
        self._by_part: Dict[Any, int] = {}
        self._styles = StyleTable(doc)
        self._numbering = numbering_part(doc)
        self._begin()

    def _begin(self):
        self._formats: List[Any] = []
        self._format_no: Dict[str, int] = {}
        self._used_styles: Dict[str, Any] = {}
        self._used_lists: Dict[str, Any] = {}
        self._used_files: List[int] = []

    def read(self, lead, tbl, after) -> Dict[str, Any]:
        """读一张附表：表题段落、表格、表后空段。"""
        self._begin()
        out = {"lead": [self.paragraph(p) for p in lead], "table": self.table(tbl),
               "after": [self.paragraph(p) for p in after]}
        numbering = {"lists": self._used_lists, "definitions": self._list_definitions()}
        return {**out, "formats": self._formats, "styles": self._used_styles,
                "numbering": numbering if self._used_lists else {}, "files": self._used_files}

    # ---- 字段

    def _format(self, el, skip=()) -> Dict[str, int]:
        if el is None:
            return {}
        fields = [self.node(child) for child in el if isinstance(child.tag, str)
                  and child.tag not in skip and self._keep(child, el)]
        key = json.dumps(fields, ensure_ascii=False)
        if key not in self._format_no:
            self._format_no[key] = len(self._formats)
            self._formats.append(fields)
        return {"format": self._format_no[key]}

    def _keep(self, el, parent=None) -> bool:
        # 格式里的 ins 只是"这一段、这一行是新插入的"记号，不像正文里那样包着内容
        mark = el.tag in _UNWRAP and parent is not None and parent.tag in (W + "rPr", W + "trPr")
        if el.tag in _REVISED or mark:
            self.notes.add("修订痕迹按接受修订处理")
            return False
        return el.tag not in _TRACES

    def node(self, el) -> List[Any]:
        """一个元素 → ``[名字, 属性, 子项或文字]``，后两项没有就省略。"""
        attrs = {}
        for name, value in el.attrib.items():
            if _volatile(name) or (el.tag == "{%s}docPr" % NS["wp"] and name == "id"):
                continue
            if name.startswith(_R):
                value = f"#{self._file(value)}"
            attrs[_attribute(name)] = value
        if el.tag in STYLE_REFS:
            attrs["val"] = self._style(STYLE_REFS[el.tag], el.get(W + "val"))
        elif el.tag == W + "numId":
            self._list(el.get(W + "val"))
        kids = [self.node(child) for child in el if isinstance(child.tag, str) and self._keep(child, el)]
        body = kids or el.text or None
        if isinstance(body, str) and not body.strip() and el.tag not in (W + "t", W + "delText"):
            body = None
        return [_short(el.tag)] + ([attrs] if attrs or body else []) + ([body] if body else [])

    # ---- 结构

    def table(self, tbl) -> Dict[str, Any]:
        grid = [_int(col.get(W + "w")) for col in tbl.findall(W + "tblGrid/" + W + "gridCol")]
        if tbl.find(f"{W}tblPr/{W}tblStyle") is None:
            self._default_style("table")
        return {"grid": grid, **self._format(tbl.find(W + "tblPr")),
                "rows": [self._row(tr, grid) for tr in tbl.findall(W + "tr")]}

    def _row(self, tr, grid) -> Dict[str, Any]:
        out = self._format(tr.find(W + "trPr"))
        exception = self._format(tr.find(W + "tblPrEx"))
        if exception:
            out["exception"] = exception["format"]
        before = tr.find(W + "trPr/" + W + "gridBefore")
        start = _int(before.get(W + "val")) if before is not None else 0
        cells = out["cells"] = []
        for tc in tr.findall(W + "tc"):
            pr = tc.find(W + "tcPr")
            cell = self._format(pr, _CELL_PLACE)
            span = pr.find(W + "gridSpan") if pr is not None else None
            span = _int(span.get(W + "val")) if span is not None else 1
            if span != 1:
                cell["span"] = span
            merge = pr.find(W + "vMerge") if pr is not None else None
            if merge is not None:
                cell["merge"] = merge.get(W + "val") or "continue"
            width = pr.find(W + "tcW") if pr is not None else None
            width = (width.get(W + "type"), width.get(W + "w")) if width is not None else None
            if width != ("dxa", str(sum(grid[start:start + span]))):
                cell["width"] = list(width) if width else None      # 与列边界对不上的才单独记
            cell["content"] = self._content(tc)
            cells.append(cell)
            start += span
        return out

    def _content(self, tc) -> List[Any]:
        out = []
        for el in tc:
            if el.tag == W + "p":
                out.append(self.paragraph(el))
            elif el.tag == W + "tbl":
                out.append(self.table(el))
            elif el.tag != W + "tcPr" and el.tag not in _TRACES:
                self.notes.add("格内有认不出的内容，没有存")
        return out

    def paragraph(self, p) -> Dict[str, Any]:
        if p.find(f"{W}pPr/{W}pStyle") is None:
            self._default_style("paragraph")
        out = self._format(p.find(W + "pPr"), (W + "sectPr",))
        runs = self._runs(p)
        if runs:
            out["runs"] = runs
        return out

    def _runs(self, parent) -> List[Any]:
        out = []
        for el in parent:
            if not isinstance(el.tag, str) or el.tag == W + "pPr" or not self._keep(el):
                continue
            if el.tag in _UNWRAP:
                if el.tag != W + "smartTag":
                    self.notes.add("修订痕迹按接受修订处理")
                out += self._runs(el)
            elif el.tag == W + "r":
                out.append(self._run(el))
            else:
                part = self._part(el)
                if part:
                    out.append({"node": part})
        return out

    def _run(self, r) -> Dict[str, Any]:
        out = self._format(r.find(W + "rPr"))
        parts = []
        for el in r:
            if not isinstance(el.tag, str) or el.tag == W + "rPr" or not self._keep(el):
                continue
            text = (el.text or "") if el.tag == W + "t" else None
            if text is not None and not any(ch in text for ch in "\t\r\n"):
                # 没声明保留空格的首尾空格 Word 不显示
                parts.append(text if el.get(XML_SPACE) == "preserve" else text.strip(" "))
            else:
                part = self._part(el)
                if part:
                    parts.append(part)
        if len(parts) == 1 and isinstance(parts[0], str):
            out["text"] = parts[0]
        elif parts:
            out["parts"] = parts
        return out

    def _part(self, el):
        try:
            return self.node(el)
        except Unsupported as e:
            self.notes.add(str(e))
            return None

    # ---- 引用

    def _default_style(self, kind: str) -> None:
        """没写样式的段落和表格用的是文档默认样式，记在空名称下。"""
        default = self._styles.default.get(kind)
        if default is not None:
            self._style(kind, default.get(W + "styleId"), "")

    def _style(self, kind: str, style_id: str, name: Optional[str] = None) -> str:
        name = self._styles.name(kind, style_id) if name is None else name
        key = f"{kind}:{name}"
        if key not in self._used_styles:
            self._used_styles[key] = None                       # 先占位，防样式互相引用
            chain = self._styles.chain(kind, style_id)
            for style in chain:
                self._note_lists(style["fields"])
            self._used_styles[key] = chain
        return name

    def _note_lists(self, fields) -> None:
        for field in fields:
            if field[0] == "numId":
                self._list(field[1]["val"])
            elif isinstance(field[-1], list):
                self._note_lists(field[-1])

    def _list(self, num_id: str) -> None:
        if num_id in self._used_lists or self._numbering is None:
            return
        num = next((n for n in self._numbering.findall(W + "num") if n.get(W + "numId") == num_id), None)
        link = num.find(W + "abstractNumId") if num is not None else None
        if link is None:
            return
        entry = self._used_lists[num_id] = {"definition": link.get(W + "val")}
        overrides = [self.node(el) for el in num.findall(W + "lvlOverride")]
        if overrides:
            entry["overrides"] = overrides

    def _list_definitions(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        while True:
            # 编号定义里可能引用样式，样式又带出新的编号，读到不再增加为止
            todo = {entry["definition"] for entry in self._used_lists.values()} - set(out)
            if not todo:
                return out
            for wanted in sorted(todo):
                el = next((a for a in self._numbering.findall(W + "abstractNum")
                           if a.get(W + "abstractNumId") == wanted), None)
                out[wanted] = [] if el is None else [
                    self.node(child) for child in el if child.tag not in LIST_IDENTITY]

    def _file(self, rid: str) -> int:
        rel = self.doc.part.rels.get(rid)
        if rel is None:
            raise Unsupported("有图片或对象在原报告里就找不到文件，没有存")
        if rel.is_external:
            raise Unsupported("有图片或对象链接到报告外面，没有存")
        part = rel.target_part
        if part not in self._by_part:
            kind = part.content_type or ""
            if kind.startswith("image/") and not part.rels:
                blob, ext, bundle = part.blob, os.path.splitext(str(part.partname))[1] or ".bin", False
            else:
                blob, ext, bundle = pack_part(part), ".zip", True
            self._by_part[part] = len(self.files)
            self.files.append({"sha256": hashlib.sha256(blob).hexdigest(), "blob": blob, "ext": ext,
                               "content_type": kind, "reltype": rel.reltype, "bundle": bundle})
        index = self._by_part[part]
        if index not in self._used_files:
            self._used_files.append(index)
        return self._used_files.index(index)


def _int(value) -> int:
    try:
        return int(float(value or 0))
    except ValueError:
        return 0


def numbering_part(doc):
    try:
        return doc.part.numbering_part.element
    except (AttributeError, KeyError, NotImplementedError):
        return None


class StyleTable:
    """一份文档的样式：按编号找名称，按名称找定义。"""

    def __init__(self, doc):
        self.element = doc.styles.element
        self.by_id, self.by_name, self.default = {}, {}, {}
        for el in self.element.findall(W + "style"):
            self.add(el)

    def add(self, el) -> None:
        kind, name = el.get(W + "type"), el.find(W + "name")
        name = name.get(W + "val") if name is not None else el.get(W + "styleId")
        self.by_id[kind, el.get(W + "styleId")] = (name, el)
        self.by_name.setdefault((kind, name.lower()), el)
        if el.get(W + "default") in ("1", "true", "on"):
            self.default[kind] = el

    def name(self, kind, style_id) -> str:
        return self.by_id.get((kind, style_id), (style_id, None))[0]

    def chain(self, kind, style_id) -> List[Dict[str, Any]]:
        """样式定义，从自己往上直到不再继承。"""
        out, seen = [], set()
        el = self.by_id.get((kind, style_id), (None, None))[1]
        while el is not None and el not in seen:
            seen.add(el)
            out.append({"name": el.find(W + "name").get(W + "val") if el.find(W + "name") is not None else "",
                        "fields": [self._plain(child) for child in el if child.tag[len(W):] in _STYLE_PARTS]})
            parent = el.find(W + "basedOn")
            el = self.by_id.get((kind, parent.get(W + "val")), (None, None))[1] if parent is not None else None
        return out

    def _plain(self, el) -> List[Any]:
        attrs = {_attribute(k): v for k, v in el.attrib.items() if not _volatile(k)}
        kids = [self._plain(child) for child in el if isinstance(child.tag, str) and child.tag not in _REVISED]
        return [_short(el.tag)] + ([attrs] if attrs or kids else []) + ([kids] if kids else [])


# ------------------------------------------------------------------ 嵌入图表

def pack_part(part) -> bytes:
    """图表这类带附属文件的部件，连同它引用的一起装成一个包。同样的内容装出来逐字节相同。"""
    order, todo, entries = {part: 0}, [part], []
    while todo:
        current = todo.pop(0)
        links = []
        for rid, rel in sorted(current.rels.items()):
            if rel.is_external:
                links.append([rid, rel.reltype, None, rel.target_ref])
                continue
            target = rel.target_part
            if target not in order:
                order[target] = len(order)
                todo.append(target)
            links.append([rid, rel.reltype, order[target], ""])
        entries.append((str(current.partname), current.content_type, links, current.blob))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        def write(name, blob):
            z.writestr(zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0)), blob)
        write("parts.json", json.dumps([entry[:3] for entry in entries], ensure_ascii=False))
        for i, entry in enumerate(entries):
            write(f"{i}.bin", entry[3])
    return out.getvalue()


def unpack_part(blob: bytes, name: str, package) -> Part:
    """``pack_part`` 的反向：在目标文档里重建部件，``name`` 用来起不会重名的文件名。"""
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        entries = json.loads(z.read("parts.json"))
        blobs = [z.read(f"{i}.bin") for i in range(len(entries))]
    made = []
    for i, ((partname, content_type, _), data) in enumerate(zip(entries, blobs)):
        folder, file = os.path.split(partname)
        uri = PackURI(f"{folder}/{name}-{i}{os.path.splitext(file)[1]}")
        made.append(Part(uri, content_type, data, package))
    for part, (_, _, links) in zip(made, entries):
        for rid, reltype, target, ref in links:
            part.load_rel(reltype, ref if target is None else made[target], rid, target is None)
    return made[0]
