"""把附表里那张 HTML 报告截图换成我们截的。

存档报告里截图就在**结论那一格**，三段式：

    段0  left    系统100用户并发…；满足测试目标。
    段1  center  [图片]
    段2  center  图1-1 HTML报告图

三段在原型里都现成，所以插图也是**换内容不造结构**：段1 里已经有一个
`<w:drawing>`，把它引用的图片换成我们的 PNG 就行，`wp:inline`、`a:graphic`、
边距、居中这些一个都不用自己拼。

**宽度沿用原型，高度按截图比例重算。** 用户的原话：图的宽高比天然不一样——
不同任务的事务数不同，Statistics 表行数就不同。所以只有宽度该保持一致（版面对齐），
高度必须跟着内容走；沿用原型高度会把图压扁或拉长。
"""

from __future__ import annotations

import os
import struct
from typing import Optional, Tuple

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
WP = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"

EMU_PER_INCH = 914400


def png_size(data: bytes) -> Optional[Tuple[int, int]]:
    """读 PNG 的像素宽高。

    只认 PNG——我们自己截的图就是 PNG，不必为了通用性把 JPEG/GIF 的头也解一遍，
    那反而多几处会出错的地方。
    """
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    try:
        w, h = struct.unpack(">II", data[16:24])
    except struct.error:
        return None
    return (w, h) if w and h else None


def replace_in_table(doc, tbl, image_path: str, slot: int = 0) -> dict:
    """把表格里第 slot 个图片位换成 image_path。

    doc   目标文档（图片要作为它的一部分入包，关系 id 也从它拿）
    tbl   已经插进 doc 的那张附表（lxml 元素）
    slot  第几个图片位。样表原型带 3 个（存档里常见响应时间图/CPU图/吞吐量图），
          用户给几张就换几张，**剩下的位子必须删掉**——它们引用的 rId 是被抠的
          那份报告里的图，留着就是悬空引用。
    """
    if not (os.path.isabs(image_path) and os.path.isfile(image_path)):
        return {"ok": False, "error": f"截图不存在：{image_path}"}

    drawings = list(tbl.iter(W + "drawing"))
    if not drawings:
        return {"ok": False, "error": "原型表里没有图片位，无处可换"}
    if slot >= len(drawings):
        return {"ok": False, "error": f"原型表只有 {len(drawings)} 个图片位"}

    with open(image_path, "rb") as f:
        blob = f.read()
    size = png_size(blob)
    if not size:
        return {"ok": False, "error": "截图不是有效的 PNG"}
    px_w, px_h = size

    # 把图片作为目标文档的一部分入包，拿到它在这份文档里的关系 id。
    # **必须用目标文档的 rId**：原型是从别的报告 deepcopy 来的，里面那个 rId
    # 指向的是那份文档的图，搬过来就是个悬空引用，Word 打开会显示红叉。
    try:
        rid, _image = doc.part.get_or_add_image(image_path)
    except Exception as e:  # noqa: BLE001  python-docx 各版本抛的类型不一
        return {"ok": False, "error": f"图片入包失败：{e}"}

    dr = drawings[slot]
    blip = dr.find(".//" + A + "blip")
    if blip is None:
        return {"ok": False, "error": "图片元素里没有 blip"}
    blip.set(R + "embed", rid)

    # 宽度沿用原型（版面对齐），高度按截图比例重算——
    # 不同任务的事务数不同、表格行数不同，宽高比天然不一样，沿用原型高度会变形
    ext = dr.find(".//" + WP + "extent")
    if ext is None:
        return {"ok": False, "error": "图片元素里没有 extent"}
    cx = int(ext.get("cx") or 0) or int(6.15 * EMU_PER_INCH)
    cy = max(1, round(cx * px_h / px_w))
    ext.set("cx", str(cx))
    ext.set("cy", str(cy))

    # a:ext 是图形自身的尺寸，跟 wp:extent 是两处，只改一处 Word 会按另一处显示
    for a_ext in dr.iter(A + "ext"):
        a_ext.set("cx", str(cx))
        a_ext.set("cy", str(cy))

    # docPr 的 id 在一份文档里要唯一：多张附表各带一张图，都用原型那个 id
    # 的话 Word 会提示文档有问题
    for doc_pr in dr.iter(WP + "docPr"):
        doc_pr.set("id", str(doc.part.next_id))
        doc_pr.set("name", os.path.basename(image_path))

    return {
        "ok": True, "rid": rid,
        "px": [px_w, px_h],
        "inches": [round(cx / EMU_PER_INCH, 2), round(cy / EMU_PER_INCH, 2)],
    }
