"""环境信息提取模块 - 从报告文档提取环境配置信息

返回纯 dict，无 Pydantic 依赖。
"""

import logging
import re
from typing import Dict, Tuple, Optional, List

from docx.table import Table

from bizcore.shared.env_data import count_env_devices

logger = logging.getLogger(__name__)


def _clean_table_data(table: Table) -> List[List[str]]:
    """
    统一清洗表格数据 - 处理所有行的合并单元格
    """
    cleaned_data = []

    for row_idx, row in enumerate(table.rows):
        seen_ids = set()
        unique_cells = []

        for cell in row.cells:
            cell_id = id(cell)
            if cell_id not in seen_ids:
                seen_ids.add(cell_id)
                unique_cells.append(cell)

        row_texts = [cell.text.strip() for cell in unique_cells]
        cleaned_data.append(row_texts)

    return cleaned_data


def _is_table_header(cells: List[str]) -> bool:
    """检测是否是设备表头行"""
    if not cells:
        return False

    first_col = cells[0]
    has_terminal = "终端类别" in first_col or "终端类型" in first_col
    has_model = any("型号" in cell for cell in cells)
    has_config = any("配置" in cell for cell in cells)

    return has_terminal and (has_model or has_config)


def _detect_device_type(first_col: str, current_section: Optional[str]) -> str:
    """检测设备类型"""
    if "客户端" in first_col:
        return "client"
    elif "服务器" in first_col or "服务器端" in first_col:
        return "server"

    if current_section:
        return current_section

    return "undefined"


# 终端类别里的类型后缀（含尾部序号），去掉它剩下的才是"类别"：
# 「负载均衡服务器端」-> 负载均衡，「应用服务器端1」-> 应用，「客户端2」-> ""
_TYPE_SUFFIX_RE = re.compile(r"(客户端|服务器端|服务器)\s*\d*\s*$")


def _next_device_number(existing_devices: Dict) -> int:
    """设备编号是按出现顺序生成的序号，不从终端类别里解析

    曾经按 `客户端(\\d+)` / `服务器端?(\\d+)` 从名称里抠数字当键，两台设备
    会撞在同一个键上互相覆盖：「负载均衡服务器端」没有数字 -> 落到 1，
    紧跟着的「应用服务器端1」解析出 1 -> 也落到 1，结果第一台的名称和
    软硬件被第二台盖掉，整份报告少一台服务器。名称里的数字是客户自己写的
    标签(可以重复、可以跳号、可以没有)，不是编号，一律追加不复用。
    """
    existing_nums = list(existing_devices.keys())
    return max(existing_nums) + 1 if existing_nums else 1


def _extract_from_cleaned_data(cleaned_table: List[List[str]]) -> Dict:
    """从清洗后的表格数据中提取环境信息"""
    env_data = {
        "客户端": {},
        "服务器": {},
        "未定义": {},
    }

    current_section = None
    current_device = None

    for row_idx, cells in enumerate(cleaned_table):
        first_col = cells[0] if cells else ""

        # 检测区域标题
        if re.search(r"一[、\.]?\s*测试设备", first_col) or re.search(
            r"测试设备", first_col
        ):
            section = "client"
        elif re.search(r"二[、\.]?\s*运行环境", first_col) or re.search(
            r"运行环境", first_col
        ):
            section = "server"
        else:
            section = None

        if section:
            current_section = section
            continue

        # 检测表头行
        if _is_table_header(cells):
            current_device = None
            continue

        # 跳过表头
        if first_col and (
            first_col.startswith("终端类别") or first_col.startswith("终端类型")
        ):
            continue

        # 检查延续行
        is_continuation = False
        if not first_col and current_device and len(cells) >= 3:
            if "硬件" in cells[2] or "软件" in cells[2]:
                is_continuation = True

        if not first_col and not is_continuation:
            continue

        # 提取设备信息
        if len(cells) >= 3:
            config_type = cells[2] if len(cells) > 2 else ""
            config_content = cells[3] if len(cells) > 3 else ""

            is_hardware = "硬件" in config_type
            is_software = "软件" in config_type

            if is_hardware or is_software:
                is_new_device = False

                if not current_device:
                    is_new_device = True
                elif is_continuation:
                    is_new_device = False
                else:
                    current_first_col = current_device.get("first_col", "")
                    current_model = current_device.get("model", "")
                    new_model = cells[1] if len(cells) > 1 else ""

                    if first_col and first_col != current_first_col:
                        is_new_device = True
                    elif (
                        first_col == current_first_col
                        and new_model
                        and new_model != current_model
                    ):
                        is_new_device = True

                if is_new_device:
                    device_type = _detect_device_type(first_col, current_section)

                    if device_type == "client":
                        device_dict = env_data["客户端"]
                        type_name = "客户端"
                    elif device_type == "server":
                        device_dict = env_data["服务器"]
                        type_name = "服务器"
                    else:
                        device_dict = env_data["未定义"]
                        type_name = "未定义"

                    device_num = _next_device_number(device_dict)

                    device_dict[device_num] = {
                        "类别": "",
                        "型号": "",
                        "硬件": "",
                        "软件": "",
                        "名称": "",
                    }

                    # 名称是终端类别格的原文，导出时原样写回文档
                    name = first_col.strip()
                    device_dict[device_num]["名称"] = name

                    if device_type in ("client", "server"):
                        category_info = _TYPE_SUFFIX_RE.sub("", name).strip()
                    else:
                        category_info = name

                    if category_info:
                        device_dict[device_num]["类别"] = category_info

                    model_info = cells[1] if len(cells) > 1 else ""
                    if model_info:
                        device_dict[device_num]["型号"] = model_info

                    current_device = {
                        "type": device_type,
                        "type_name": type_name,
                        "num": device_num,
                        "dict": device_dict,
                        "first_col": first_col,
                        "model": model_info,
                    }

                if is_hardware:
                    current_device["dict"][current_device["num"]]["硬件"] = config_content
                elif is_software:
                    current_device["dict"][current_device["num"]]["软件"] = config_content

    return env_data


def _score_env_table(cleaned_table: List[List[str]]) -> int:
    """对一张已清洗的表格打分，判断是否为环境信息表

    四要素表头特征（单机版可能没有"二、运行环境"，所以不依赖区段名）：
        - 终端类别 / 终端类型
        - 型号 + 编号/IP
        - 硬件 + 配置
        - 软件 + 配置
    """
    joined = "|".join(cell for row in cleaned_table for cell in row)
    score = 0
    if "终端类别" in joined or "终端类型" in joined:
        score += 1
    if "型号" in joined and ("编号" in joined or "IP" in joined):
        score += 1
    if "硬件" in joined and "配置" in joined:
        score += 1
    if "软件" in joined and "配置" in joined:
        score += 1
    return score


def _find_env_table(doc) -> Optional[List[List[str]]]:
    """扫描全部 doc.tables，按四要素表头打分，返回分数最高且 ≥3 的环境表"""
    best_score = 0
    best_table = None
    for table in doc.tables:
        cleaned = _clean_table_data(table)
        score = _score_env_table(cleaned)
        if score >= 3 and score > best_score:
            best_score = score
            best_table = cleaned
    return best_table


def extract_environment_info_from_doc(doc) -> Tuple[int, int, int, Dict]:
    """
    从已加载的 Document 对象提取环境信息

    通过表头四要素（终端类别 / 型号·编号·IP / 硬件配置 / 软件配置）
    扫描全部表格定位环境信息表，不依赖固定索引或"一、/二、"区段名，
    单机版报告也能覆盖。

    Args:
        doc: 已加载的 python-docx Document 对象

    Returns:
        (client_count, server_count, undefined_count, env_data_dict)
    """
    cleaned_table = _find_env_table(doc)
    if cleaned_table is None:
        raise ValueError("未在文档中找到环境信息表（缺少终端类别/型号/硬件配置/软件配置等表头特征）")

    env_data = _extract_from_cleaned_data(cleaned_table)

    client_count, server_count, undefined_count = count_env_devices(env_data)

    return client_count, server_count, undefined_count, env_data
