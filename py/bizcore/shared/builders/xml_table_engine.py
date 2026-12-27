"""通用 XML 表格引擎

由 layout 元数据驱动的表格渲染与放置。能力严格收敛为两个原语：

1. 指定单元格填充数据——两种定位形态：
   - static_slots：按行首标签定位
   - 表内占位符：制件时单元格内容写成 ``{{字段}}``，渲染时按数据替换
     （公共框架字段推荐用这种，所有形式的组件共用同一套字段名）
2. 复制指定行的格式，填充数据后整体插回原位置（repeat_regions，多行数据加行）

放置方式只有一种：替换模版文档中的关键字占位符（如 ``{{技术指标A表格}}``）。
模版必须严格符合要求：占位符缺失、数据为空等一律抛错，由调用方警告并跳过，
不做任何兜底处理。

两个入口：
- render_table(template_xml, layout, data)  用数据渲染一张表格 XML
- place_table(doc, table_xml, marker)  用表格替换文档中的占位符段落

layout 元数据格式（存 TableTemplate.extra_metadata["layout"]）::

    {
      "static_slots": [
        {"locate": {"row_label": "测试目标", "offset": 0}, "field": "goal", "cell": 1}
      ],
      "repeat_regions": [
        {"name": "rows",
         "locate": {"header_label": "序号"},
         "prototype": {"rows": 1},
         "columns": ["seq", "name", "description", "result"]}
      ]
    }

- static_slots: 按行首单元格文本定位行（offset 为向下偏移行数），填 cell 索引处的单元格
- repeat_regions: 定位二选一——header_label 定位表头行（locate.occurrence 指定
  第几次出现，默认1，用于同名表头的多个区段），原型组紧随其后；或
  marker_row=true（定位符所在行即首个原型行，表头措辞用户可自由改）。
  按数据记录克隆填充后替换原型行。columns 为原型组每行的字段映射：
  rows=1 时是扁平列表（按单元格顺序，null 表示保持模板原样）；
  rows>1 时是列表的列表（每原型行一个）。
  cell_counts 可声明允许的原型行格数集合（如质量特性表 [4,5]：模版可带
  或不带末列"通过"），入库校验按集合放行；填充时超出实际格数的列映射
  自动跳过，故同一声明兼容两种表。
  keep_vmerge=true 时克隆行保留原型行的 vMerge（默认单行原型会剥掉，避免
  模板残留的合并把数据行粘起来）。用于行区左侧有跨行合并标签列的表：
  克隆行带着 vMerge=continue，标签的合并范围才随行数自动延长，如设备使用
  申请确认单的"设备状态"列。
  inherit_rpr=true 时原型组里没有 run 的空格子沿用首行同一列的 run 格式
  （定位符只写在首行，另外几行常是空格子，填进去的字否则会落到段落标记
  的格式上）。如委托单的运行环境四行。
  when_empty 声明数据为空的处理：'error'（默认，抛错）/
  'remove_section'（移除表头+原型行+empty_remove.rows_above 行上方标题）/
  'keep_header'（仅移除原型行，出空表）/
  'remove_table'（移除整张表及其抬头，Word 自动编号的后续章节号自行前移。
  仅 fill_table_in_place 支持，且要求该表只有这一个重复区。empty_remove 声明
  连带范围：until_heading=true 向上逐段移除直到删掉一个标题样式段落或碰到
  非段落为止（适配"抬头+备注/来源段"等不同段数的模版）；或 paragraphs_above=N
  固定删 N 段；elements_after=N 连带移除表后 N 个元素——如性能节表后的
  示例详情表与其表号段）。

layout 顶层 when_all_empty='keep_all' 是逐区 when_empty 的例外：所有重复区
都没数据时整表原封不动，逐区的 when_empty 一概不执行，定位符也保留。
用于环境表——只有"有客户端没服务器"时才裁掉"二、运行环境"，整表没数据
时它是一张要人工填的空表，删了就没得填了；留着的 {{环境设备区}} 同
"这是xxx" 关键字，是导出后人工待办的标记（是"全文无 {{}} 残留"的唯一例外）。

数据格式::

    {"goal": "...", "scene": "...",
     "rows": [{"seq": "1", "name": "...", ...}, ...]}
"""
import copy
import logging
import re
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

NAMESPACES = {
    'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main',
}
W_NS = NAMESPACES['w']
W = f'{{{W_NS}}}'


def _register_ns():
    for prefix, uri in NAMESPACES.items():
        ET.register_namespace(prefix, uri)


def _convert_text_to_word_xml_elements(parent_run: ET.Element, text: str) -> None:
    """将包含特殊字符的文本转换为 Word XML 元素

    处理：换行符(\\n, \\r\\n) -> <w:br/>；制表符(\\t) -> <w:tab/>；
    XML 特殊字符由 ElementTree 自动转义。
    """
    lines = text.replace('\r\n', '\n').split('\n')
    for i, line in enumerate(lines):
        parts = line.split('\t')
        for j, part in enumerate(parts):
            if part:
                t_elem = ET.SubElement(parent_run, f'{W}t')
                t_elem.set('{http://www.w3.org/XML/1998/namespace}space', 'preserve')
                t_elem.text = part
            if j < len(parts) - 1:
                ET.SubElement(parent_run, f'{W}tab')
        if i < len(lines) - 1:
            ET.SubElement(parent_run, f'{W}br')


def _element_text(elem: ET.Element) -> str:
    """取元素内所有 w:t 文本"""
    return ''.join(t.text or '' for t in elem.iter(f'{W}t'))


def _row_label(row: ET.Element) -> str:
    """取行首单元格文本（去空白）"""
    cells = row.findall(f'{W}tc')
    if not cells:
        return ''
    return _element_text(cells[0]).strip()


def fill_table_cell(cell: ET.Element, text: str) -> None:
    """原语1：清空单元格内容并填入文本，保留第一个段落与首个 run 的格式"""
    text = text if text is not None else ''
    paragraphs = cell.findall(f'{W}p')
    if not paragraphs:
        paragraph = ET.SubElement(cell, f'{W}p')
    else:
        paragraph = paragraphs[0]
        for p in paragraphs[1:]:
            cell.remove(p)

    first_run_rPr = None
    for child in list(paragraph):
        if child.tag == f'{W}pPr':
            continue
        if child.tag == f'{W}r' and first_run_rPr is None:
            rPr = child.find(f'{W}rPr')
            if rPr is not None:
                first_run_rPr = copy.deepcopy(rPr)
        paragraph.remove(child)

    run = ET.SubElement(paragraph, f'{W}r')
    if first_run_rPr is not None:
        run.insert(0, first_run_rPr)
    _convert_text_to_word_xml_elements(run, str(text))


def _clear_vmerge(cell: ET.Element) -> None:
    """剥离单元格的纵向合并标记

    从真实报告提取的原型行常带 vMerge 噪音，克隆为独立数据行时必须剥掉，
    否则相邻行会呈现残留的合并状态。
    """
    tcPr = cell.find(f'{W}tcPr')
    if tcPr is None:
        return
    vm = tcPr.find(f'{W}vMerge')
    if vm is not None:
        tcPr.remove(vm)


def _find_row_index(rows: List[ET.Element], label: str, occurrence: int = 1) -> Optional[int]:
    """按行首单元格文本定位行（整格全等匹配，模版必须严格符合 layout 声明）

    occurrence: 匹配第几次出现（从1起），用于同名表头的多个区段
    （如环境表客户端/服务器两个区的表头行首格都是"终端类别"）。
    """
    label = label.strip()
    seen = 0
    for i, row in enumerate(rows):
        if _row_label(row) == label:
            seen += 1
            if seen == occurrence:
                return i
    return None


def _fill_row_cells(row: ET.Element, column_fields: List[Optional[str]], record: Dict) -> None:
    """按列字段映射填充一行；字段为 None 的单元格保持模板原样"""
    cells = row.findall(f'{W}tc')
    for idx, field in enumerate(column_fields):
        if field is None or idx >= len(cells):
            continue
        value = record.get(field)
        if value is None:
            continue
        fill_table_cell(cells[idx], str(value))


def _first_run_rpr(cell: ET.Element) -> Optional[ET.Element]:
    """格子里第一个带格式的 run 的 rPr（没有 run 或都没格式返回 None）"""
    for run in cell.iter(f'{W}r'):
        rpr = run.find(f'{W}rPr')
        if rpr is not None:
            return rpr
    return None


def _inherit_rpr(source_row: ET.Element, rows: List[ET.Element]) -> None:
    """原型组里空着待填的格子，沿用首行同一列的 run 格式

    定位符只写在首行，那一行的格子有 run（带格式）；后面的原型行常常是
    空格子，连 run 都没有——填进去的字会落到段落标记的格式上（委托单的
    运行环境四行就是：首行有定位符 run，另外三行是空格子，段落标记是红的）。
    """
    src_cells = source_row.findall(f'{W}tc')
    for row in rows:
        for idx, cell in enumerate(row.findall(f'{W}tc')):
            if idx >= len(src_cells) or _first_run_rpr(cell) is not None:
                continue
            rpr = _first_run_rpr(src_cells[idx])
            paragraph = cell.find(f'{W}p')
            if rpr is None or paragraph is None:
                continue
            run = ET.SubElement(paragraph, f'{W}r')
            run.append(copy.deepcopy(rpr))


def _render_repeat_region(
    tbl: ET.Element, region: Dict, records: Optional[List[Dict]], marker: str = None
) -> None:
    """原语2：复制原型行格式，逐条数据填充后插回原型行位置

    定位（locate）二选一：
    - {'header_label': ..., 'occurrence': N}：按表头行首格文本定位，原型行紧随其后
    - {'marker_row': true}：定位符所在行即首个原型行（表内定位符模式，
      表头措辞可由用户自由修改而不影响定位）

    数据为空时按 when_empty 声明处理：
    - 'error'（默认）：抛错，由调用方警告并跳过
    - 'remove_section'：移除整个区段（表头行+原型行，外加 empty_remove.rows_above
      声明的表头上方标题行数）。如环境表服务器区，0 服务器拓扑属正常情况。
    - 'keep_header'：仅移除原型行，表头保留（出一张无数据行的空表）。
      如用例表，项目无该类型需求时输出空表而非残留占位符。
    """
    when_empty = region.get('when_empty', 'error')
    if not records and when_empty == 'error':
        raise ValueError(f"重复区数据为空: {region.get('name', 'rows')}")
    if not records and when_empty == 'remove_table':
        # 整表移除在 fill_table_in_place 层处理(需要操作表外段落),
        # 走到这里说明调用方式不支持(如 render_table/place_table 路径)
        raise ValueError(
            f"when_empty=remove_table 仅支持表内定位符原地填充: {region.get('name', 'rows')}")

    rows = tbl.findall(f'{W}tr')
    locate = region['locate']
    if locate.get('marker_row'):
        if not marker:
            raise ValueError("marker_row 定位需要传入 marker")
        proto_start = None
        for i, row in enumerate(rows):
            if marker in _element_text(row):
                proto_start = i
                break
        if proto_start is None:
            raise ValueError(f"定位符所在行未找到: {marker}")
        header_idx = proto_start - 1  # remove_section 语义下的"表头"即上一行
    else:
        header_label = locate['header_label']
        header_idx = _find_row_index(rows, header_label, locate.get('occurrence', 1))
        if header_idx is None:
            raise ValueError(f"重复区表头行未找到: {header_label}")
        proto_start = header_idx + 1

    proto_count = region.get('prototype', {}).get('rows', 1)
    proto_rows = rows[proto_start:proto_start + proto_count]
    if len(proto_rows) < proto_count:
        raise ValueError(f"重复区原型行不足: 需要{proto_count}行, 实际{len(proto_rows)}行")

    if not records:
        if when_empty == 'remove_section':
            # 移除区段：表头上方标题行 + 表头行 + 原型行
            rows_above = region.get('empty_remove', {}).get('rows_above', 0)
            start = max(header_idx - rows_above, 0)
            for r in rows[start:proto_start + proto_count]:
                tbl.remove(r)
        else:  # keep_header：仅移除原型行
            for r in proto_rows:
                tbl.remove(r)
        return

    columns = region['columns']
    # 归一化为 每原型行一个字段列表
    row_columns: List[List[Optional[str]]]
    if columns and isinstance(columns[0], list):
        row_columns = columns
    else:
        row_columns = [columns]
    if len(row_columns) != proto_count:
        raise ValueError(f"columns 行数({len(row_columns)})与原型行数({proto_count})不一致")

    if region.get('inherit_rpr'):
        _inherit_rpr(proto_rows[0], proto_rows[1:])

    new_rows: List[ET.Element] = []
    for rec in records:
        for k, proto in enumerate(proto_rows):
            row = copy.deepcopy(proto)
            # 单行原型剥掉模板残留的 vMerge（否则数据行会被模板残留的合并粘起来）；
            # 多行原型组保留组内合并（如硬件/软件行对）；
            # keep_vmerge 声明的区段也保留——行区左侧有跨行合并的标签列时，
            # 克隆行必须带着 vMerge=continue，标签的合并范围才会随行数延长
            # （如设备申请单的"设备状态"列）
            if proto_count == 1 and not region.get('keep_vmerge'):
                for c in row.findall(f'{W}tc'):
                    _clear_vmerge(c)
            _fill_row_cells(row, row_columns[k], rec)
            new_rows.append(row)

    # 替换原型行：在首个原型行位置插入新行
    children = list(tbl)
    insert_pos = children.index(proto_rows[0])
    for r in proto_rows:
        tbl.remove(r)
    for offset, row in enumerate(new_rows):
        tbl.insert(insert_pos + offset, row)


def _render_static_slots(tbl: ET.Element, slots: List[Dict], data: Dict) -> None:
    for slot in slots:
        field = slot['field']
        value = data.get(field)
        if value is None:
            continue
        rows = tbl.findall(f'{W}tr')
        locate = slot['locate']
        idx = _find_row_index(rows, locate['row_label'])
        if idx is None:
            raise ValueError(f"静态槽定位失败: {locate['row_label']}")
        idx += locate.get('offset', 0)
        if idx >= len(rows):
            raise ValueError(f"静态槽偏移越界: {locate}")
        cells = rows[idx].findall(f'{W}tc')
        cell_idx = slot.get('cell', 1)
        if cell_idx >= len(cells):
            cell_idx = len(cells) - 1
        fill_table_cell(cells[cell_idx], str(value))


_CELL_MARKER_RE = re.compile(r'^\{\{([^{}]+)\}\}$')


def _render_marker_cells(tbl: ET.Element, data: Dict) -> None:
    """替换表内占位符单元格（单元格内容恰为 {{字段}} 的，整格填充为数据值）

    占位符由制件工具写入（单 run 干净文本），字段缺失按严格原则抛错。
    """
    for tc in tbl.iter(f'{W}tc'):
        m = _CELL_MARKER_RE.match(_element_text(tc).strip())
        if not m:
            continue
        field = m.group(1)
        if field not in data or data[field] is None:
            raise ValueError(f"表内占位符缺少数据字段: {field}")
        fill_table_cell(tc, str(data[field]))


def render_table(template_xml: str, layout: Dict, data: Dict, marker: str = None) -> str:
    """用数据渲染表格模板

    Args:
        template_xml: 表格模板 XML（w:tbl 根元素）
        layout: layout 元数据（见模块 docstring）
        data: 数据字典；静态槽按 field 取值，重复区按 region name 取记录列表
        marker: 表内定位符文本（marker_row 定位的重复区需要）

    Returns:
        渲染后的表格 XML 字符串

    Raises:
        ValueError: 模版或数据不符合要求（定位失败、数据为空等）
    """
    _register_ns()
    tbl = ET.fromstring(template_xml)
    if tbl.tag != f'{W}tbl':
        raise ValueError(f"模板根元素不是 w:tbl: {tbl.tag}")

    regions = layout.get('repeat_regions', [])
    # 表级例外：所有重复区都空时整表原封不动（见 when_all_empty），
    # 逐区的 when_empty 一概不执行，定位符也保留。环境表的
    # "0 服务器删二、运行环境"是"有客户端没服务器"才成立的裁剪，
    # 整表没数据时那是一张要人工填的空表，删了就没得填了；
    # 留着的 {{环境设备区}} 同 "这是xxx" 关键字，是人工待办标记。
    if (regions and layout.get('when_all_empty') == 'keep_all'
            and not any(data.get(r.get('name', 'rows')) for r in regions)):
        return template_xml

    for region in regions:
        records = data.get(region.get('name', 'rows'))
        _render_repeat_region(tbl, region, records, marker=marker)

    _render_static_slots(tbl, layout.get('static_slots', []), data)
    _render_marker_cells(tbl, data)

    return ET.tostring(tbl, encoding='unicode')


# ==================== 文档放置（基于 python-docx / lxml） ====================

def _lxml_qn(tag: str) -> str:
    return f'{W}{tag}'


def _para_text_lxml(p) -> str:
    return ''.join(t.text or '' for t in p.iter(_lxml_qn('t')))


def _enforce_table_font_size(tbl, half_points: int) -> None:
    """给表内全部文字写入明确字号，避免继承模板中错误的原型行字号。"""
    from pybase.docx.oxml import _RPR_ORDER, ensure_rpr, set_val

    value = str(half_points)
    for run in tbl.iter(_lxml_qn('r')):
        rpr = ensure_rpr(run)
        set_val(rpr, 'w:sz', value, _RPR_ORDER)
        set_val(rpr, 'w:szCs', value, _RPR_ORDER)


def place_table(doc, table_xml: str, marker: str):
    """用渲染好的表格替换文档中的占位符段落

    Args:
        doc: python-docx Document 对象
        table_xml: 渲染好的表格 XML
        marker: 占位符文本（如 "{{技术指标A表格}}"）

    Returns:
        插入的表格 lxml 元素

    Raises:
        ValueError: 占位符未找到（模版不符合要求，调用方警告并跳过）
    """
    from docx.oxml import parse_xml

    body = doc.element.body
    tbl = parse_xml(table_xml)

    for p in body.iter(_lxml_qn('p')):
        if marker in _para_text_lxml(p):
            p.getparent().replace(p, tbl)
            return tbl

    raise ValueError(f"占位符未找到: {marker}")


_UNTIL_HEADING_CAP = 5  # until_heading 向上删除段落的安全上限


def _remove_table_with_headings(tbl, empty_remove: Dict, heading_style_ids) -> None:
    """移除整张表及其抬头(章节号为 Word 自动编号,删除后后续节号自动前移)

    向上范围二选一:
    - until_heading: 逐段上删,删掉一个标题样式段落即止(碰到非段落也止);
      适配抬头与表之间还有来源段/备注段等段数不一的模版
    - paragraphs_above: 固定删 N 段
    向下 elements_after: 连带移除表后 N 个元素(不越过 sectPr)。
    """
    parent = tbl.getparent()

    def _p_style(p_elem):
        ppr = p_elem.find(_lxml_qn('pPr'))
        style = ppr.find(_lxml_qn('pStyle')) if ppr is not None else None
        return style.get(_lxml_qn('val')) if style is not None else None

    if empty_remove.get('until_heading'):
        removed = 0
        prev = tbl.getprevious()
        while prev is not None and removed < _UNTIL_HEADING_CAP:
            if prev.tag != _lxml_qn('p'):
                break
            target = prev
            prev = prev.getprevious()
            is_heading = _p_style(target) in heading_style_ids
            parent.remove(target)
            removed += 1
            if is_heading:
                break
    else:
        paragraphs_above = empty_remove.get('paragraphs_above', 0)
        removed = 0
        prev = tbl.getprevious()
        while prev is not None and removed < paragraphs_above:
            if prev.tag != _lxml_qn('p'):
                break
            target = prev
            prev = prev.getprevious()
            parent.remove(target)
            removed += 1

    elements_after = empty_remove.get('elements_after', 0)
    nxt = tbl.getnext()
    removed_after = 0
    while nxt is not None and removed_after < elements_after:
        if nxt.tag == _lxml_qn('sectPr'):
            break
        target = nxt
        nxt = nxt.getnext()
        parent.remove(target)
        removed_after += 1

    parent.remove(tbl)


def fill_table_in_place(doc, marker: str, layout: Dict, data: Dict,
                        post_fill=None) -> bool:
    """按表内定位符找到文档中的表，原地渲染

    与 place_table（段落定位符，整表放置）相对：表本身留在文档里，
    样式与静态行天然一致，只按 layout 展开填充区。定位符写在原型行内，
    渲染时随原型行被数据行替换或移除，不会残留。

    Args:
        doc: python-docx Document 对象
        marker: 表内定位符文本（如 "{{环境设备区}}"）
        layout: 表结构声明（同 render_table）
        data: 数据字典（同 render_table）
        post_fill: 填充完成后的回调 ``(tbl 元素) -> None``，拿到的是已经填好、
            已挂回文档的表。导出增强（加粗、合并单元格）走这里——它们可以改变
            行内格数，所以必须在按列号填充**之后**跑；也只有这一刻还知道
            "这张表是哪个定位符填出来的"（定位符已随原型行被数据替换掉了）。
            数据为空整表移除时不调用。

    Returns:
        True = 数据为空且按 when_empty=remove_table 移除了整表及抬头；
        False = 正常原地渲染

    Raises:
        ValueError: 含定位符的表未找到（声明与文件不符），或结构不符合 layout
    """
    from docx.oxml import parse_xml

    for tbl in doc.element.body.iter(_lxml_qn('tbl')):
        text = ''.join(t.text or '' for t in tbl.iter(_lxml_qn('t')))
        if marker in text:
            regions = layout.get('repeat_regions', [])
            # remove_table:声明区数据为空时整表(含抬头)移除,不进入渲染
            if (len(regions) == 1
                    and regions[0].get('when_empty') == 'remove_table'
                    and not data.get(regions[0].get('name', 'rows'))):
                heading_ids = {s.style_id for s in doc.styles
                               if s.name and s.name.startswith('Heading')}
                _remove_table_with_headings(
                    tbl, regions[0].get('empty_remove', {}), heading_ids)
                return True
            new_xml = render_table(tbl.xml, layout, data, marker=marker)
            new_tbl = parse_xml(new_xml)
            font_size = layout.get('enforce_font_size_half_points')
            if font_size is not None:
                _enforce_table_font_size(new_tbl, int(font_size))
            tbl.getparent().replace(tbl, new_tbl)
            if post_fill is not None:
                post_fill(new_tbl)
            return False

    raise ValueError(f"表内定位符未找到: {marker}")
