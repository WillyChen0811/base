"""性能附表 / 技术指标附表的字体字号标准——**生成与格式检查共用这一份**。

只管本程序按数据做的附表。从报告读入的原表格式照原报告，不按这里改，怎么分见 ``appendix_origin``。

两张附表格式一样（都由 `perf/appendix.fill` 装配，定位符不同而已）。用户 10/25 拍板：

- 字体：中文宋体；英文、数字等能用 Times New Roman 的都用 Times New Roman
  （`w:eastAsia`=宋体，`w:ascii/hAnsi/cs`=Times New Roman）。
- 字号：**只有附图下面的文字（图号/图题段）是五号 10.5pt**（`w:sz`=21），
  附表里其余文字——表题、表头、表内各格、结果分析——一律小四 12pt（`w:sz`=24）。

生成（`perf/prototype`）按这里写，检查/落地（`normalize`）按这里判，常量只在这里定。
认"这是不是附表""哪一段是图下面的字"也只此一份：

- 附表 = 首格文字以「测试目标」开头的表（与一致性检查认附表同一个口径）。
- 表题 = 紧挨在附表前面、以「表N-N」开头的段落（可隔一两个空段）。
- 附图下面的文字 = 附表里文字以「图N-N」开头的那一段，**只认这一个条件**
  （用户 10/25 补充）；图片后面别的说明文字仍是小四。
"""

from __future__ import annotations

import re
from typing import Iterable, List, Set, Tuple

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"

CN_FONT = "宋体"
EN_FONT = "Times New Roman"
BODY_SZ = "24"            # 小四 12pt：附表里除附图下面文字以外的一切
FIGURE_CAPTION_SZ = "21"  # 五号 10.5pt：只有附图下面的文字

FIRST_LABEL = "测试目标"
_TABLE_TITLE = re.compile(r"^表\s*[\d.]+\s*-\s*\d+")
_FIGURE_NO = re.compile(r"^图\s*\d+\s*-\s*\d+")


def _text(el) -> str:
    return "".join(t.text or "" for t in el.iter(W + "t"))


def is_appendix_table(tbl) -> bool:
    return tbl.tag == W + "tbl" and _text(tbl).strip().startswith(FIRST_LABEL)


def appendix_titles(body_children: Iterable) -> List[Tuple]:
    """每张附表和它前面的表题段：``[(表, 表题或 None)]``。"""
    kids = list(body_children)
    out = []
    for i, el in enumerate(kids):
        if not is_appendix_table(el):
            continue
        title = None
        for j in range(i - 1, max(-1, i - 4), -1):
            if kids[j].tag != W + "p":
                break
            if _TABLE_TITLE.match(_text(kids[j]).strip()):
                title = kids[j]
                break
        out.append((el, title))
    return out


def appendix_title_paragraphs(body_children: Iterable) -> Set:
    """每张附表前面的表题段（元素集合）。"""
    return {title for _, title in appendix_titles(body_children) if title is not None}


def figure_caption_paragraphs(tbl) -> Set:
    """附表里「附图下面的文字」那些段落（元素集合）。"""
    out = set()
    for p in tbl.iter(W + "p"):
        txt = _text(p).strip()
        if txt and _FIGURE_NO.match(txt):
            out.add(p)
    return out


def want_sz(p, figure_captions: Set) -> str:
    return FIGURE_CAPTION_SZ if p in figure_captions else BODY_SZ


# ---------------------------------------------------------------- 生成侧

def set_fonts(rpr, ensure_child, rpr_order) -> None:
    fonts = ensure_child(rpr, "w:rFonts", rpr_order)
    fonts.set(W + "eastAsia", CN_FONT)
    for a in ("ascii", "hAnsi", "cs"):
        fonts.set(W + a, EN_FONT)


def format_appendix(tbl, caption_p=None) -> None:
    """生成时把一张附表（连表题段）整个按标准写一遍：每个 run 与段落标记。

    只动 rFonts 与 sz/szCs，不碰别的（加粗、对齐、结构都不动）。
    """
    from pybase.docx.oxml import (_PPR_ORDER, _RPR_ORDER, ensure_child,
                                  ensure_ppr, ensure_rpr)

    figs = figure_caption_paragraphs(tbl)
    paras = list(tbl.iter(W + "p"))
    if caption_p is not None:
        paras.append(caption_p)
    for p in paras:
        sz = want_sz(p, figs)
        rprs = [ensure_child(ensure_ppr(p), "w:rPr", _PPR_ORDER)]
        rprs += [ensure_rpr(r) for r in p.findall(W + "r")]
        for rpr in rprs:
            set_fonts(rpr, ensure_child, _RPR_ORDER)
            ensure_child(rpr, "w:sz", _RPR_ORDER).set(W + "val", sz)
            ensure_child(rpr, "w:szCs", _RPR_ORDER).set(W + "val", sz)

