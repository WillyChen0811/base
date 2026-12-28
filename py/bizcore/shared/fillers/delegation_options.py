"""委托单三块勾选（软件类型、检测类型、测试范围）的选项和值的对应。

导出打勾、读回勾选、拿勾选跟报告比对都用这一份。
"""
import logging
import re
from typing import Dict, List

from bizcore.shared.report_labels import is_placeholder
from bizcore.shared.requirement_tree import canonical_type

logger = logging.getLogger(__name__)

# 模版里印着的选项（顺序即模版里的顺序）
检测类型选项 = ('评估测试', '确认测试', '鉴定测试', '验收测试', '系统测试')
质量特性选项 = ('功能性', '性能效率', '兼容性', '易用性', '可靠性',
                '信息安全性', '维护性', '可移植性', '用户文档集')

嵌入式, 非嵌入式 = '嵌入式软件', '非嵌入式软件'
嵌入式子项 = ('嵌入式操作系统', '嵌入式应用软件')
非嵌入式子项 = ('系统软件', '支持软件', '应用软件')

# 需求类型 -> 模版措辞。技术指标不是独立的检测项目，并进功能性
DETECTION_ITEM_LABELS = {
    '功能': '功能性', '技术指标': '功能性', '性能': '性能效率',
    '兼容性': '兼容性', '易用性': '易用性', '可靠性': '可靠性',
    '信息安全性': '信息安全性', '维护性': '维护性', '可移植性': '可移植性',
}


def 检测类型核心(value: str) -> str:
    """「软件产品鉴定测试」/「鉴定测试」/「鉴定」->「鉴定」

    库里这几种写法都可能出现（界面上是自由输入，上传时按编号第 7 位预填的是
    短写法），前后缀各自剥，不要求成对出现。
    """
    v = value.strip()
    if v.startswith('软件产品'):
        v = v[len('软件产品'):]
    if v.endswith('测试') and len(v) > len('测试'):
        v = v[:-len('测试')]
    return v


def 软件类型选项(value: str) -> List[str]:
    """软件类型的值 -> [大类, 子项]；子项不在模版那一级里时只给大类

    「应用软件」与「非嵌入式软件（应用软件）」两种写法都在用，归到同一组勾。
    """
    v = value.strip()
    if not v or is_placeholder(v):
        return []
    m = re.match(r'^(非?嵌入式软件)\s*[（(]\s*(.+?)\s*[)）]$', v)
    top, sub = m.groups() if m else (None, v)
    if top is None:
        top = 嵌入式 if sub == 嵌入式 or sub in 嵌入式子项 else 非嵌入式
    if sub in (嵌入式子项 if top == 嵌入式 else 非嵌入式子项):
        return [top, sub]
    if sub != top:
        logger.warning("委托单软件类型没有对应的子项，只勾大类: %s", value)
    return [top]


def 同一大类(value: str, top: str) -> bool:
    """软件类型的值是不是属于这个大类"""
    return 软件类型选项(value)[:1] == [top]


def 质量特性标签(requirement_types) -> List[str]:
    """需求类型 -> 模版「测试范围」里的选项，按模版顺序（导出打勾与读回比对共用）"""
    present = set()
    for raw_type in requirement_types:
        # 库里的类型名先过一遍别名归一（性能效率->性能、功能性->功能），
        # 口径与写入端同一份，不在这里另认一套写法
        req_type = canonical_type(raw_type)
        label = DETECTION_ITEM_LABELS.get(req_type)
        if label is None and req_type in 质量特性选项:
            label = req_type          # 用户文档集：模版里单列一行
        if label is None:
            logger.warning("委托单质量特性未知的需求类型，未打勾: %s", raw_type)
            continue
        present.add(label)
    return [o for o in 质量特性选项 if o in present]


def 同一个勾选值(field: str, a: str, b: str) -> bool:
    """「鉴定」与「软件产品鉴定测试」、「应用软件」与「非嵌入式软件（应用软件）」是一回事"""
    if field == '检测类型':
        return 检测类型核心(a) == 检测类型核心(b)
    if field == '软件类型':
        return bool(a and b) and 软件类型选项(a) == 软件类型选项(b)
    return a == b


def compare_scope(ticked, requirement_types: List[str]) -> Dict:
    """委托单「测试范围」勾的质量特性，对报告实有的需求类型

    **只提醒、不写**：测试范围在报告里没有字段，是需求决定的，差了要改的是需求。
    技术指标并进功能性，口径与导出打勾同一份。老模版的「功能性」是预先勾好的，
    所以"只勾了功能性"不代表客户认真勾过。

    Returns: {ticked, present, only_ticked: 勾了但没有需求, only_present: 有需求但没勾}
    """
    present = 质量特性标签(requirement_types)
    ordered = [o for o in 质量特性选项 if o in ticked]
    return {
        "ticked": ordered,
        "present": present,
        "only_ticked": [o for o in ordered if o not in present],
        # 一项都没勾 = 客户没填这一格，不逐条报"没勾"
        "only_present": [o for o in present if o not in ordered] if ordered else [],
    }
