"""导出增强:文档类型 → 填完一张表之后怎么排版。

**这里已经不是注册表了,是 `shared/rules` 的一个视图**。增强与一致性检查、报告
检修本来就是同一件事的三个用途(查 / 改 / 导出),清单只该有一份;这个模块留着,
是因为"增强"这个词在库里(`material_templates.enhancements` 存的就是规则名)、
在界面上、在导出组件里都已经叫开了,换名字要动一大片而没有收益。

分工仍旧划得很死:

- **填充**(机制2,``shared/fillers/registry.py``)负责"这格写什么字",按 layout
  的列映射逐格填,列数必须与模版对得上;
- **增强**负责"填完之后这张表长什么样"——加粗、合并、改样式。它跑在填充之后、
  拿到的是已经填好的表元素,所以**可以改变格数**。反过来不成立:合并做进 layout
  就会让引擎的 ``cells[idx]`` 整体错位。

挂载点是 (doc_type, marker)。``enabled_by_default`` 决定新模版默认开不开,用户可以
在模版上逐个关掉——所以增强一律只做"锦上添花"的排版,**关掉之后文档必须仍然是
对的**。

加一个增强 = 往 ``shared/rules`` 的清单里加一行(带 ``markers`` 与 ``apply``)+ 写
它的 apply 函数,不改界面。
"""
from dataclasses import dataclass
from typing import Callable, Dict, List

from bizcore.shared import rules


@dataclass(frozen=True)
class Enhancement:
    """一个导出增强(由规则清单里的一行生成)

    Attributes:
        name: 内部标识,存进 material_templates.enhancements(JSON 数组)
        label: 界面名
        description: 界面上的一句话说明,要讲清"开了会变成什么样"
        doc_types: 适用的文档类型 name;空 = 不限类型
        markers: 作用在哪些定位符填出来的表上
        apply: (tbl 元素, 数据行) -> 统计字典
        enabled_by_default: 新模版是否默认勾上
    """

    name: str
    label: str
    description: str
    doc_types: tuple
    markers: tuple
    apply: Callable
    enabled_by_default: bool = False


def _of(rule: "rules.Rule") -> Enhancement:
    return Enhancement(
        name=rule.name,
        label=rule.title,
        description=rule.note,
        doc_types=rule.doc_types,
        markers=rule.markers,
        apply=rule.apply_fn(),
        enabled_by_default=rule.enabled_by_default,
    )


ENHANCEMENTS: Dict[str, Enhancement] = {
    r.name: _of(r) for r in rules.RULES if r.can_export
}


def enhancements_for_doc_type(doc_type: str) -> List[Enhancement]:
    """某个文档类型能用哪些增强(界面列勾选项用这个)"""
    return [_of(r) for r in rules.export_rules(doc_type)]


def enhancements_for_marker(marker: str, enabled: List[str]) -> List[Enhancement]:
    """填某个定位符时该跑哪些增强

    Args:
        marker: 定位符名(不带花括号)
        enabled: 本次导出启用的增强名(模版上勾的那些)
    """
    return [_of(r) for r in rules.export_rules_for_marker(marker, enabled)]
