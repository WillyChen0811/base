"""关键字默认配置(由原 convert_data 特判链逐条翻译,行为一致)

这份清单就是"当前版本的默认关键字",怎么进到库里由 shared/seeding 统一管理:
新增的自动补,用户没改过的跟着版本更新,改过的保留并在设置页里问。
原先那份 ADDITIVE_DEFAULT_MARKERS 白名单(要人工记得往里加,漏一条存量库就
永远缺一条)已经不需要了。
"""
from typing import List, Dict

F = 'field'
C = 'converter'

DEFAULT_KEYWORDS: List[Dict] = [
    # 检测类型
    {'marker': '这是检测类型', 'source_type': C, 'converter': '检测类型名称',
     'description': '软件产品X测试(自动补前后缀)'},
    {'marker': '检测类型勾选', 'source_type': C, 'converter': '检测类型勾选',
     'description': '复选框:□ X测试 -> ☑ X测试'},
    # 基本信息直取字段
    {'marker': '这是系统名称', 'source_type': F, 'field': '系统名称'},
    {'marker': '这是版本号', 'source_type': F, 'field': '版本号'},
    {'marker': '这是委托单位', 'source_type': F, 'field': '委托单位'},
    {'marker': '这是单位地址', 'source_type': F, 'field': '单位地址'},
    {'marker': '这是开发单位', 'source_type': F, 'field': '开发单位'},
    {'marker': '这是联系人', 'source_type': F, 'field': '联系人'},
    {'marker': '这是电话', 'source_type': F, 'field': '电话'},
    {'marker': '这是邮编', 'source_type': F, 'field': '邮编'},
    {'marker': '这是邮政编码', 'source_type': F, 'field': '邮编', 'description': '邮编的别名'},
    {'marker': '这是邮箱', 'source_type': F, 'field': '邮箱'},
    {'marker': '这是电子邮箱', 'source_type': F, 'field': '邮箱', 'description': '邮箱的别名'},
    {'marker': '这是测试地点', 'source_type': F, 'field': '测试地点'},
    {'marker': '这是项目负责人', 'source_type': F, 'field': '项目负责人'},
    {'marker': '这是网络类型', 'source_type': F, 'field': '网络类型'},
    {'marker': '这是测试工具', 'source_type': F, 'field': '测试工具'},
    {'marker': '这是软件概要', 'source_type': F, 'field': '软件概要'},
    {'marker': '这是样品路径', 'source_type': F, 'field': '样品路径'},
    {'marker': '这是MD5值', 'source_type': F, 'field': 'MD5值'},
    # 项目编号
    {'marker': '这是项目编号', 'source_type': F, 'field': '项目编号'},
    {'marker': '这是页眉项目编号', 'source_type': C, 'converter': '页眉项目编号',
     'description': '项目编号+检测类型后缀(-P/-J/-W/-Y);新格式编号自带类型字母,原样返回'},
    {'marker': '这是报告编号', 'source_type': C, 'converter': '报告编号',
     'description': '打印在报告上的报告号(旧 …-JB01;新 T761912260403J08121)'},
    # 人员
    {'marker': '这是测试人员', 'source_type': F, 'field': '测试人员'},
    {'marker': '这是测试组成员', 'source_type': C, 'converter': '测试组成员',
     'description': '项目负责人、测试人员'},
    # 回归(缺陷记录):整份文档一个值,每节表头那行直接写这两个标记
    {'marker': '这是回归测试人员', 'source_type': F, 'field': '回归测试人员'},
    {'marker': '这是回归测试日期', 'source_type': F, 'field': '回归测试日期'},
    # 报告日期三态
    {'marker': '这是纯文报告日期', 'source_type': C, 'converter': '纯文报告日期',
     'description': '中文数字,年份两位(二六年一月五日)'},
    {'marker': '这是数文报告日期', 'source_type': C, 'converter': '数文报告日期',
     'description': '阿拉伯数字中文格式(2026年1月5日)'},
    {'marker': '这是纯数报告日期', 'source_type': C, 'converter': '纯数报告日期',
     'description': '点分(2026.1.5)'},
    # 接收日期
    {'marker': '这是数文接收日期', 'source_type': F, 'field': '接收日期'},
    {'marker': '这是纯数接收日期', 'source_type': C, 'converter': '简易点分日期',
     'params': {'源字段': '接收日期'}},
    {'marker': '这是纯数委托日期', 'source_type': C, 'converter': '简易点分日期',
     'params': {'源字段': '接收日期'}, 'description': '与纯数接收日期同值'},
    # 检测时间
    {'marker': '这是数文检测日期', 'source_type': F, 'field': '检测时间'},
    {'marker': '这是纯数检测日期', 'source_type': C, 'converter': '简易点分日期',
     'params': {'源字段': '检测时间'}},
    # 日期范围
    {'marker': '这是纯数测试日期范围', 'source_type': C, 'converter': '纯数测试日期范围',
     'description': '纯数接收-纯数报告'},
    {'marker': '这是数文测试日期范围', 'source_type': C, 'converter': '数文测试日期范围',
     'description': '数文接收至数文报告'},
    # 软件类型
    {'marker': '这是软件类型', 'source_type': F, 'field': '软件类型'},
    {'marker': '软件类型勾选', 'source_type': C, 'converter': '软件类型勾选',
     'description': '复选框:嵌入式/非嵌入式层级勾选'},
    # 需求统计
    {'marker': '这是列表大功能项', 'source_type': C, 'converter': '大功能项列表',
     'description': '功能需求一级标题,顿号连接'},
    {'marker': '这是数目大功能项', 'source_type': C, 'converter': '大功能项数目'},
    # 病毒检查(手工填写优先,否则按测试日期匹配病毒库)
    {'marker': '这是病毒检查', 'source_type': C, 'converter': '病毒库匹配',
     'params': {'日期源字段': '检测时间'},
     'description': '“软件名”版本（病毒库：测试日期前一天）;表单手工填写优先'},
    # 计划"测试说明"表的检测项目清单(按报告实有类型,与计划节序一致)
    {'marker': '这是符合性结论', 'source_type': C, 'converter': '符合性结论',
     'description': '第一章「综上所述，该系统X…」的符合/不符合'},
    {'marker': '这是检测项目', 'source_type': C, 'converter': '检测项目',
     'description': '用户文档集及产品质量的功能性、性能效率、…(按报告实有类型)'},
    # 计划3.2.x章节号(用例/记录来源段引用;按报告实有特性动态编号)
    {'marker': '这是计划章号用户文档集', 'source_type': C, 'converter': '计划章号',
     'params': {'类型': '用户文档集'}},
    {'marker': '这是计划章号功能性', 'source_type': C, 'converter': '计划章号',
     'params': {'类型': '功能'}},
    {'marker': '这是计划章号技术指标', 'source_type': C, 'converter': '计划章号',
     'params': {'类型': '技术指标'}},
    {'marker': '这是计划章号性能效率', 'source_type': C, 'converter': '计划章号',
     'params': {'类型': '性能'}},
    {'marker': '这是计划章号兼容性', 'source_type': C, 'converter': '计划章号',
     'params': {'类型': '兼容性'}},
    {'marker': '这是计划章号易用性', 'source_type': C, 'converter': '计划章号',
     'params': {'类型': '易用性'}},
    {'marker': '这是计划章号可靠性', 'source_type': C, 'converter': '计划章号',
     'params': {'类型': '可靠性'}},
    {'marker': '这是计划章号信息安全性', 'source_type': C, 'converter': '计划章号',
     'params': {'类型': '信息安全性'}},
    {'marker': '这是计划章号维护性', 'source_type': C, 'converter': '计划章号',
     'params': {'类型': '维护性'}},
    {'marker': '这是计划章号可移植性', 'source_type': C, 'converter': '计划章号',
     'params': {'类型': '可移植性'}},
]
