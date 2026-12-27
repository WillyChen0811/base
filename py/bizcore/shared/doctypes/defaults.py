"""文档类型的默认清单

一条 = 一种文档类型(报告/测试记录/…)。类型本身只是个标识,它的价值在于
**增强功能按类型挂载**:每个导出增强声明自己适用于哪些类型(见 enhancements.py),
模版选了类型,能开哪些增强就定了。

与"材料分类"(material_categories)是两回事,别混:
- 分类回答"导出后落到项目下哪个目录"(6 个标准子目录之一);
- 类型回答"这份文档是什么,能对它做哪些额外处理"。
一个分类下有多种类型(过程材料里既有测试记录也有测试用例),
同一类型也可能落不同目录,所以是两列而不是一列。

清单可以在设置页增删改(经 shared/seeding 走指纹比对,用户改过的不会被版本
覆盖)。但**增强函数是代码提供的**,自建类型只是一个没挂增强的标签——
与关键字换算器同规矩:加类型=界面点一下,加功能=加一个具名函数。
"""
from typing import Dict, List

# name 是内部标识(material_templates.doc_type 存的值,增强按它匹配),
# display_name 是界面名。name 一经发布不要改——改了等于换了个类型,
# 挂在旧 name 上的模版会变成"没有类型"。
DEFAULT_DOC_TYPES: List[Dict] = [
    {'name': 'report', 'display_name': '报告'},
    {'name': 'test_record', 'display_name': '测试记录'},
    {'name': 'test_case', 'display_name': '测试用例'},
    {'name': 'test_plan', 'display_name': '测试计划'},
    {'name': 'defect_record', 'display_name': '缺陷记录'},
    {'name': 'delegation', 'display_name': '委托单'},
    {'name': 'requirement', 'display_name': '需求'},
    {'name': 'field_record', 'display_name': '现场检测记录表'},
    {'name': 'device_apply', 'display_name': '设备借阅单'},
    {'name': 'other', 'display_name': '其他'},
]
