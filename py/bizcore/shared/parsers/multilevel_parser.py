"""多层级表格解析器

将多层级格式的表格（从左到右逐列表示不同层级）转换为标准三列格式。

多层级解析为「手动模式」：仅在用户主动勾选时触发，触发后即按多层级处理，
不再做自动检测/智能判断（早期的自动检测会把基本信息表误判为多层级表）。

支持：
- 智能识别每个单元格的层级
- 标记重复内容（延续上一行）
- 支持1-7级层级
- 用户可调整层级标记后再转换
"""

import os
import logging
from typing import List, Dict, Any, Optional
from dataclasses import dataclass, field

from pybase.sheets import load_sheets, sheet_names

logger = logging.getLogger(__name__)

# 层级颜色配置（前端使用）
LEVEL_COLORS = {
    1: "#1890ff",  # 蓝
    2: "#52c41a",  # 绿
    3: "#fadb14",  # 黄
    4: "#fa8c16",  # 橙
    5: "#f5222d",  # 红
    6: "#722ed1",  # 紫
    7: "#13c2c2",  # 青
}
REPEAT_COLOR = "#f0f0f0"  # 灰色 - 重复/延续
MAX_LEVELS = 7


@dataclass
class CellInfo:
    """单元格信息"""
    value: str
    column_index: int
    suggested_level: Optional[int] = None  # 建议的层级 (1-7)，None表示非层级内容
    is_repeat: bool = False  # 是否是重复内容（延续上一行）
    is_description: bool = False  # 是否是描述列


@dataclass
class RowInfo:
    """行信息"""
    row_index: int
    cells: List[CellInfo] = field(default_factory=list)


@dataclass
class MultilevelParseResult:
    """多层级解析结果"""
    is_multilevel: bool  # 是否是多层级格式
    columns: List[str]  # 列名列表
    rows: List[RowInfo]  # 行数据
    suggested_description_column: int  # 建议的描述列索引（从0开始）
    total_rows: int
    detected_levels: int  # 检测到的层级数


def normalize_cell_text(text: str) -> str:
    """归一化单元格文本：换行统一为 \\n（Excel 单元格内换行可能带 \\r），去除首尾空白

    换行契约：单元格内换行以 \\n 入库，输出端（template_renderer、
    xml_table_engine）负责渲染为 <w:br/>。
    """
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def parse_multilevel_table(
    rows_data: List[List[str]],
    columns: List[str],
    has_header: bool = True,
) -> MultilevelParseResult:
    """
    解析多层级表格，返回带层级标记的数据

    多层级为手动模式：调用即按多层级处理，不做自动检测。描述列默认取最后一列，
    首列若为序号列则跳过；用户可在编辑界面再调整。

    Args:
        rows_data: 表格数据（包含表头行如果 has_header=True）
        columns: 列名列表
        has_header: 第一行是否是表头

    Returns:
        MultilevelParseResult
    """
    # 去除表头
    data_rows = rows_data[1:] if has_header else rows_data

    col_count = len(columns)
    if col_count == 0:
        # 无可解析的表格内容
        return MultilevelParseResult(
            is_multilevel=False,
            columns=columns,
            rows=[],
            suggested_description_column=-1,
            total_rows=len(data_rows),
            detected_levels=0
        )

    # 确定层级列范围与描述列
    first_col_is_serial = _is_serial_column(data_rows, 0)
    start_level_col = 1 if first_col_is_serial else 0
    desc_col = col_count - 1  # 默认最后一列为描述列
    detected_levels = min(max(desc_col - start_level_col, 0), MAX_LEVELS)

    # 记录每个层级上一次出现的值，用于判断重复
    last_values = {}  # level -> value

    parsed_rows = []

    for row_idx, row in enumerate(data_rows):
        row_info = RowInfo(row_index=row_idx)

        for col_idx in range(col_count):
            cell_value = row[col_idx].strip() if col_idx < len(row) and row[col_idx] else ""

            cell_info = CellInfo(
                value=cell_value,
                column_index=col_idx
            )

            # 判断是否是描述列
            if col_idx == desc_col:
                cell_info.is_description = True
            # 判断是否是序号列（跳过）
            elif col_idx < start_level_col:
                cell_info.suggested_level = None
            # 判断是否是层级列
            elif col_idx < desc_col:
                level = col_idx - start_level_col + 1
                if level <= MAX_LEVELS:
                    if cell_value:
                        # 检查是否重复
                        if level in last_values and last_values[level] == cell_value:
                            cell_info.suggested_level = level
                            cell_info.is_repeat = True
                        else:
                            cell_info.suggested_level = level
                            cell_info.is_repeat = False
                            # 更新该层级的值，并清除更深层级的记录
                            last_values[level] = cell_value
                            for deeper_level in range(level + 1, MAX_LEVELS + 1):
                                last_values.pop(deeper_level, None)
                    else:
                        cell_info.suggested_level = None

            row_info.cells.append(cell_info)

        parsed_rows.append(row_info)

    return MultilevelParseResult(
        is_multilevel=True,
        columns=columns,
        rows=parsed_rows,
        suggested_description_column=desc_col,
        total_rows=len(data_rows),
        detected_levels=detected_levels
    )


def _is_serial_column(rows: List[List[str]], col_idx: int) -> bool:
    """判断某列是否是序号列"""
    for row in rows[:10]:  # 检查前10行
        if col_idx < len(row) and row[col_idx]:
            val = row[col_idx].strip()
            # 如果不是纯数字或很短的序号格式，则不是序号列
            if val and not (val.isdigit() or len(val) <= 5):
                return False
    return True


def convert_to_standard_format(
    rows: List[RowInfo],
    level_mapping: List[List[Optional[int]]],
    description_column: int,
    requirement_type: str = "功能"
) -> List[Dict[str, Any]]:
    """
    根据用户确认的层级标记，转换为标准三列格式

    Args:
        rows: 原始行数据
        level_mapping: 用户确认的层级标记 [row_idx][col_idx] = level or None
        description_column: 描述列索引
        requirement_type: 这一批需求算哪一类（功能/技术指标/性能效率/其他特性…）。
            **原先写死"功能"**：多层级表本来就常用来导技术指标、性能这类需求，
            写死的后果是不管界面上标成什么层级，落库全变成功能类——序号也因此
            全部并进功能类那一条编号线（CLAUDE.md："功能与技术指标的需求编号
            各编各的，不能串"）。调用方（界面选的类型）传什么就是什么。

    Returns:
        标准三列格式的需求列表
    """
    output = []
    counters = [0] * MAX_LEVELS  # 每个「实际输出深度」的计数器
    level_cols = _level_columns(level_mapping, description_column)

    # 每个层级列当前挂在哪个节点上：col -> (输出深度, 序号, output 里的下标)。
    # **新建还是沿用，只看这一格本行有没有写字**，不看写的是什么：
    # 人是按 Excel 里看到的样子分级的——格子里自己写了字就是新的一项（哪怕与上
    # 一行同名，像「物资需求申请」那样连着五行各写一条需求），留空才是合并单元格
    # 的「接着上一行」。按名字判重会把那五行并成一条，后面四条描述直接丢掉。
    state: Dict[int, tuple] = {}

    for row in rows:
        for col_idx in level_cols:
            name = row.cells[col_idx].value if col_idx < len(row.cells) else ""
            if not name:
                continue  # 留空 = 接着上一行，沿用 state 里那个节点

            # 父节点取左边最近的那一层。中间空掉的层不占位：只有一级和三级的行，
            # 三级项的父就是一级，于是编成 1.1 而不是 1.0.1；同一个一级模块下后来
            # 真出现二级模块，接着这条线排 1.3，它的三级子项再正常编 1.3.1。
            parent = None
            for c in level_cols:
                if c < col_idx and c in state:
                    parent = state[c]
            parent_depth, parent_serial = (parent[0], parent[1]) if parent else (0, "")

            depth = parent_depth + 1
            if depth > MAX_LEVELS:
                continue

            counters[depth - 1] += 1
            for i in range(depth, MAX_LEVELS):
                counters[i] = 0
            serial = (f"{parent_serial}.{counters[depth - 1]}"
                      if parent_serial else str(counters[depth - 1]))

            output.append({
                "requirement_seq": serial,
                "requirement_name": name,
                "requirement_description": "",
                "has_description": False,
                "requirement_type": requirement_type,
                "test_result": ""
            })
            state[col_idx] = (depth, serial, len(output) - 1)
            # 换了这一层，右边各层的挂靠作废（上一个模块的子项不能跟过来）
            for c in level_cols:
                if c > col_idx:
                    state.pop(c, None)

        # 描述归最深的那一层
        leaf_cols = [c for c in level_cols if c in state]
        if not leaf_cols:
            continue
        description = ""
        if description_column < len(row.cells):
            description = row.cells[description_column].value
        if not description:
            continue
        item = output[state[leaf_cols[-1]][2]]
        # 层级列整行留空、只有描述的行：描述接到上一行那个节点后面，不另起一条，
        # 也不丢掉
        item["requirement_description"] = (
            f"{item['requirement_description']}\n{description}"
            if item["requirement_description"] else description)
        item["has_description"] = True

    return output


def _level_columns(level_mapping: List[List[Optional[int]]],
                   description_column: int) -> List[int]:
    """哪些列是层级列，按从左到右的顺序。

    取自用户确认的层级标记：一列只要有任意一行标了层级就算层级列。**不能只看
    当前行**——合并单元格的写法里，一级模块那一列在第二、三行是空的，那几行的
    标记自然也是空，只看当前行就会把整行当成新的顶层模块。
    """
    cols = set()
    for row in level_mapping:
        for col_idx, level in enumerate(row):
            if level is not None and level > 0 and col_idx != description_column:
                cols.add(col_idx)
    return sorted(cols)


def parse_multilevel_from_file(file_path: str, sheet_index: int = 0) -> MultilevelParseResult:
    """
    从文件解析多层级表格（手动模式：调用即按多层级处理）

    Args:
        file_path: 文件路径 (.docx, .xlsx, .csv)
        sheet_index: Excel Sheet 索引（仅 .xlsx 有效，默认 0）

    Returns:
        MultilevelParseResult
    """
    ext = os.path.splitext(file_path)[1].lower()

    if ext == ".docx":
        return _parse_from_docx(file_path)
    elif ext in (".xlsx", ".xls"):
        return _parse_from_excel(file_path, sheet_index=sheet_index)
    elif ext == ".csv":
        return _parse_from_csv(file_path)
    else:
        raise ValueError(f"不支持的文件格式: {ext}")


def _parse_from_docx(file_path: str) -> MultilevelParseResult:
    """从 Word 文档解析"""
    from docx import Document

    doc = Document(file_path)

    if not doc.tables:
        return _from_rows([])

    # 找到最大的表格（通常是需求表格）
    largest_table = max(doc.tables, key=lambda t: len(t.rows) * len(t.columns))

    return _from_rows([[cell.text for cell in row.cells] for row in largest_table.rows])


def _parse_from_excel(file_path: str, sheet_index: int = 0) -> MultilevelParseResult:
    """从 Excel 文件解析"""
    sheets = load_sheets(file_path)
    rows_data = sheets[sheet_index][1] if sheet_index < len(sheets) else []
    return _from_rows(rows_data)


def _parse_from_csv(file_path: str) -> MultilevelParseResult:
    """从 CSV 文件解析"""
    return _from_rows(load_sheets(file_path)[0][1])


def _from_rows(rows_data: List[List[str]]) -> MultilevelParseResult:
    """行数据 → 解析结果（首行当表头）"""
    rows_data = [[normalize_cell_text(cell) for cell in row] for row in rows_data]
    if not rows_data:
        return MultilevelParseResult(
            is_multilevel=False,
            columns=[],
            rows=[],
            suggested_description_column=-1,
            total_rows=0,
            detected_levels=0
        )

    return parse_multilevel_table(rows_data, rows_data[0], has_header=True)


def list_excel_sheets(file_path: str) -> List[str]:
    """返回 Excel 文件中所有 Sheet 名称

    Args:
        file_path: Excel 文件路径

    Returns:
        Sheet 名称列表
    """
    return sheet_names(file_path)


def result_to_dict(result: MultilevelParseResult) -> Dict[str, Any]:
    """将解析结果转换为字典（用于 API 返回）"""
    rows_dict = []
    for row in result.rows:
        cells_dict = []
        for cell in row.cells:
            cells_dict.append({
                "value": cell.value,
                "column_index": cell.column_index,
                "suggested_level": cell.suggested_level,
                "is_repeat": cell.is_repeat,
                "is_description": cell.is_description
            })
        rows_dict.append({
            "row_index": row.row_index,
            "cells": cells_dict
        })

    return {
        "is_multilevel": result.is_multilevel,
        "columns": result.columns,
        "rows": rows_dict,
        "suggested_description_column": result.suggested_description_column,
        "total_rows": result.total_rows,
        "detected_levels": result.detected_levels,
        "level_colors": LEVEL_COLORS,
        "repeat_color": REPEAT_COLOR,
        "max_levels": MAX_LEVELS
    }
