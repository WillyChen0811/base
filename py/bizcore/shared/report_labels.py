"""报告基本信息字段在文档里的写法：标签别名与「这是xxx」待填标记。

读报告、读委托单、写库闸门共用这一份；字段对应哪一列在各自项目的 `report_fields`。
"""
import re
from typing import Any

# 字段名 -> 文档里可能出现的标签
FIELD_MAPPINGS = {
    "项目编号": ["项目编号"],
    "委托单位": ["委托单位", "客户名称", "甲方", "委托方"],
    "检测类型": ["检测类型", "测试类型"],
    "系统名称": ["系统名称", "软件名称", "产品名称", "软件产品"],
    "版本号": ["版本号", "软件版本", "版 本 号"],
    "报告日期": ["报告日期"],
    "单位地址": ["单位地址", "通讯地址"],
    "联系人": ["联系人", "委托方联系人"],
    "电话": ["电话", "联系电话", "手机"],
    "邮编": ["邮编", "邮政编码"],
    "邮箱": ["邮箱", "E-Mail", "Email", "电子邮箱", "E-Mail地址"],
    "开发单位": ["开发单位", "开发方", "开发单位名称"],
    "接收日期": ["接收日期", "委托日期", "委托时间"],
    "测试地点": ["测试地点", "测试场所"],
    "测试人员": ["测试人员", "测试工程师", "测试组成员"],
    "网络类型": ["网络类型"],
    "测试工具": ["测试工具"],
    "软件类型": ["软件类型"],
    "软件概要": ["软件概要", "系统概述"],
    "检测时间": ["检测时间", "测试时间"],
}

PLACEHOLDER_PREFIX = '这是'

# 多认一种待填标记的日期字段
DATE_FIELDS = {'接收日期', '报告日期', '检测时间', '回归测试日期'}

# 大写日期里零的各种写法
ZEROS = 'O〇○◯Ｏo０0'
# 模版印死的 二O 接着未替换的关键字：二O这是纯文报告日期
ZERO_PLACEHOLDER = re.compile(rf'^二[{ZEROS}]{PLACEHOLDER_PREFIX}')


def is_placeholder(value: Any, field_name: str = '') -> bool:
    """值是否是模版占位标记（这是xxx）

    日期字段多认一种：`二O这是纯文报告日期`——模版封面那格里 `二O` 是印死的，
    接着才是未替换的关键字，它不以 `这是` 开头。解析器与写库闸门共用这一份判据。
    """
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if stripped.startswith(PLACEHOLDER_PREFIX):
        return True
    return bool(field_name in DATE_FIELDS and ZERO_PLACEHOLDER.match(stripped))
