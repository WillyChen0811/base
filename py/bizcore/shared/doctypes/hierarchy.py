"""报告功能需求表的层级排版:一级加粗 + 父行合并

这张表的序号是点分层级(``1`` / ``1.1`` / ``1.1.1``),而 Word 里它只是一张
平表。层级信息全在序号串里,所以**先按序号算出每行该怎么排,再动 XML**——
两步分开,算的那半(``plan_hierarchy``)不碰文档,能单测也能给界面预览。

三条规则(``plan_hierarchy`` 的全部内容):

- **只有第一级加粗**,加粗序号与测试项目两格。1.1 起一律不加粗——层级靠
  缩进式的编号本身就看得出来,每级都加粗等于没加粗。
- **有下级的行是分组行,不是测试项**:它的"测试结果"不写通过(那格会被合并
  吃掉),没有下级的叶子行才是真正被测的东西。
- **分组行合并到末列**:测试说明那格有描述就从第 3 列起合并(描述占满右半张),
  没描述就从第 2 列起合并(测试项目占满整行,像个小标题)。

合并会改变一行里 ``<w:tc>`` 的实际个数,所以这套**只能在填充完成之后跑**,
不能做进 layout 的列映射——引擎按 ``cells[idx]`` 索引填格,合并过的行再按
原列号去填就整体错位(质量特性表"表头合并、数据行没合并"那个坑同源)。
"""
from dataclasses import dataclass
from typing import Dict, List, Optional

from docx.oxml.ns import qn

from pybase.docx.oxml import _RPR_ORDER, _TCPR_ORDER, ensure_rpr, set_val

W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'


@dataclass
class RowPlan:
    """一行的排版决定(1-based 列号,与用户口中的"第几列"一致)"""

    seq: str
    level: int              # 层级,1 = 一级
    has_child: bool         # 有没有下级(有 = 分组行)
    bold: bool              # 序号与测试项目两格是否加粗
    merge_from: Optional[int]   # 从第几列起合并到末列;None = 不合并

    def to_dict(self) -> Dict:
        return {
            'seq': self.seq,
            'level': self.level,
            'has_child': self.has_child,
            'bold': self.bold,
            'merge_from': self.merge_from,
        }


def plan_hierarchy(rows: List[Dict]) -> List[RowPlan]:
    """按序号层级算出每行怎么排(纯逻辑,不碰文档)

    Args:
        rows: 填充用的数据行,每条至少有 seq 与 description

    Returns:
        与 rows 等长、一一对应的 RowPlan 列表
    """
    seqs = [str(r.get('seq') or '').strip() for r in rows]
    # "有没有下级"要看表里真有那条行,不能只按编号形状推:1.1 在而 1 不在
    # 是常事(用户从中间开始编),那时 1.1 自己就是叶子,该写通过
    plans: List[RowPlan] = []
    for row, seq in zip(rows, seqs):
        level = seq.count('.') + 1 if seq else 1
        has_child = bool(seq) and any(
            other.startswith(seq + '.') for other in seqs if other != seq
        )
        if has_child:
            merge_from = 3 if str(row.get('description') or '').strip() else 2
        else:
            merge_from = None
        plans.append(RowPlan(
            seq=seq,
            level=level,
            has_child=has_child,
            bold=(level == 1),
            merge_from=merge_from,
        ))
    return plans


def _cell_span(tc) -> int:
    tcPr = tc.find(qn('w:tcPr'))
    if tcPr is None:
        return 1
    gs = tcPr.find(qn('w:gridSpan'))
    if gs is None:
        return 1
    try:
        return int(gs.get(qn('w:val')) or 1)
    except (TypeError, ValueError):
        return 1


def _cell_width(tc) -> int:
    tcPr = tc.find(qn('w:tcPr'))
    if tcPr is None:
        return 0
    tw = tcPr.find(qn('w:tcW'))
    if tw is None:
        return 0
    try:
        return int(tw.get(qn('w:w')) or 0)
    except (TypeError, ValueError):
        return 0


def merge_to_row_end(tr, start: int) -> bool:
    """把一行里第 start 格(0-based)之后的格并进它,合并到行末

    横向合并在 OOXML 里就是"少放几个 <w:tc>,留下的那个声明 gridSpan":
    被合并掉的格是真的不存在,不是留空。所以除了累加 gridSpan,还要
    **累加 tcW**(否则留下的格还是原来那点宽,Word 按 tblGrid 重排会走样)
    与**接上最后一格的右边框**(否则整行右侧缺一道线)。

    Returns:
        True = 确实合并了;False = 该行已经没有可并的格
    """
    cells = tr.findall(qn('w:tc'))
    if start >= len(cells) - 1:
        return False

    keep, drop = cells[start], cells[start + 1:]
    tcPr = keep.find(qn('w:tcPr'))
    if tcPr is None:
        return False

    span = _cell_span(keep) + sum(_cell_span(c) for c in drop)
    width = _cell_width(keep) + sum(_cell_width(c) for c in drop)

    set_val(tcPr, 'w:gridSpan', str(span), _TCPR_ORDER)
    tw = tcPr.find(qn('w:tcW'))
    if tw is not None and width:
        tw.set(qn('w:w'), str(width))

    # 右边框跟最后一格走:整行最右那道线本来画在被删掉的格上
    last_borders = drop[-1].find(qn('w:tcPr'))
    last_borders = last_borders.find(qn('w:tcBorders')) if last_borders is not None else None
    if last_borders is not None:
        keep_borders = tcPr.find(qn('w:tcBorders'))
        right = last_borders.find(qn('w:right'))
        if keep_borders is not None and right is not None:
            old = keep_borders.find(qn('w:right'))
            if old is not None:
                keep_borders.remove(old)
            keep_borders.append(right)

    for c in drop:
        tr.remove(c)
    return True


def bold_cell(tc) -> None:
    """把一格里的文字加粗(段落标记与每个 run 都设,新输入的字也延续)

    模版的原型行里常写着 ``<w:b w:val="0"/>``(显式不加粗),所以不能只
    "没有就建一个",得把已有那个的 val 改掉——set_val 两种情况都管。
    """
    for p in tc.iter(qn('w:p')):
        ppr = p.find(qn('w:pPr'))
        if ppr is not None:
            rpr = ppr.find(qn('w:rPr'))
            if rpr is not None:
                set_val(rpr, 'w:b', '1', _RPR_ORDER)
                set_val(rpr, 'w:bCs', '1', _RPR_ORDER)
    for r in tc.iter(qn('w:r')):
        rpr = ensure_rpr(r)
        set_val(rpr, 'w:b', '1', _RPR_ORDER)
        set_val(rpr, 'w:bCs', '1', _RPR_ORDER)


def apply_hierarchy(tbl, rows: List[Dict]) -> Dict:
    """把 plan_hierarchy 的决定落到已填充的表上

    Args:
        tbl: 填充完成的 ``<w:tbl>`` 元素
        rows: 这张表填进去的数据行(与表尾的数据行一一对应)

    Returns:
        统计 {'bold': N, 'merged': N, 'rows': N}
    """
    if not rows:
        return {'bold': 0, 'merged': 0, 'rows': 0}

    trs = tbl.findall(qn('w:tr'))
    if len(trs) < len(rows):
        raise ValueError(
            f'表内行数({len(trs)})少于数据行数({len(rows)}),无法对齐层级排版')
    # 填充区在表尾(表头在前,这张表表尾没有静态行),数据行按尾部对齐
    data_rows = trs[len(trs) - len(rows):]

    bold = merged = 0
    for tr, plan in zip(data_rows, plan_hierarchy(rows)):
        if plan.bold:
            for tc in tr.findall(qn('w:tc'))[:2]:  # 序号 + 测试项目
                bold_cell(tc)
            bold += 1
        if plan.merge_from and merge_to_row_end(tr, plan.merge_from - 1):
            merged += 1
    return {'bold': bold, 'merged': merged, 'rows': len(rows)}
