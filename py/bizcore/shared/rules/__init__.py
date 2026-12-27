"""规则清单:一条规则 = 一个判据 + 挂在哪种文档 + 能不能自动改。

**一处声明,三处用**:

    查    报告检查 —— 只报疑点,不动文档
    改    报告检修 / 三处内容统一 —— 其中改得动的那些变成可勾选的修订项
    导出  导出时直接照它生成(目前只有排版/结构类做得到,见下)

**判据由代码提供具名函数**(与关键字换算器、导出增强同规矩):加一条规则 = 写一个
具名判据 + 在这里注册一行;清单本身只声明"这条规则叫什么、挂哪种文档、查出来
能不能改"。判据不下放成数据,是因为它们多半是**跨表配对的关系**(需求末列 ↔ 附表
结论 ↔ 第一章条目),一行 `字段=值` 表达不了。

**`fix_kind` 记的是修订项的 `kind`,不是它 id 的前缀**——这两样在三条规则上就是
不一样的(id 写 `chapter:性能效率:4`、kind 却是 `chapter_line`;`tableref` vs
`table_ref`;`figure` vs `figure_no`)。记错了的后果是按 kind 过滤时那几条修订项
整批消失,而界面上只是少了几行:实测 8 份报告的"第一章缺条目"全没了,取而代之的是
一条"整段重建"——**修订项的默认动作被悄悄换掉了**。

### 为什么"能改"和"能查"要分开记

同一件事在两边的叫法本来就不一样(一致性叫 `chapter1`、检修叫 `chapter`;
一致性叫 `figure_no`、检修叫 `figure`),而检修要把"已经变成修订项的类别"从
只读疑点里去掉,免得同一件事在界面上出现两遍。这个对照原先是两处手写的字面量
集合,改一处漏一处;现在只此一份。

### 导出那一栏为什么大半是空的

三处同源那几类(叙述、名称、表号)**在导出时不可能不一致**——导出是从库里一次
生成的,天然一致;它们只在"人改过的成品文档"上才有意义。真正能直接应用到导出的
是**排版与结构类**:填完一张表之后加粗、合并单元格这些。那批就在这张表里,
`apply` 一栏写着实现在哪(`模块:函数`),`markers` 说它作用在哪个定位符填出来的
表上——**这就是原来的"导出增强"**,`shared/doctypes/enhancements` 现在是这批规则
的一个视图,材料模版仍旧按名字勾选(`material_templates.enhancements`)。

**没做的事就写没做**:哪一栏是 None/False 就是那一侧还没有,不摆永远灰着的开关。

### 导出规则与查改规则的分工

导出规则跑在**填充之后**、拿到的是已经填好的表元素,所以可以改变行内格数;
查改规则吃的是**已经导出的成品文档**。同一件事在两侧各有各的实现,不共用代码
——导出侧手里有数据(哪些是分组行一目了然),检修侧只有文档。
"""

from dataclasses import dataclass
from importlib import import_module
from typing import Callable, Dict, List, Optional, Tuple

# 文档类型:与 `doc_types` 表的 **name(内部标识)** 同一套词汇,不是界面名。
# `defaults.py` 写着"name 一经发布不要改",它才是身份;界面名是 display_name。
# 这里曾经写成中文的"报告",与导出规则那半(一直用 'report')对不上——同一份清单
# 里两套词汇,`catalog('report')` 会把查改那批规则整批漏掉。空 = 不限文档。
DOC_REPORT = "report"


@dataclass(frozen=True)
class Rule:
    """一条规则。

    `check_kind` / `fix_kind` 是这条规则在两侧产出物里的 kind:
    一致性检查报的疑点带 `kind`,检修的修订项 id 是 `<kind>:<定位>`。
    哪一栏是 None 就表示那一侧还没有——**不是"关掉了"**。
    """
    name: str
    title: str
    doc_types: Tuple[str, ...] = (DOC_REPORT,)
    check_kind: Optional[str] = None
    fix_kind: Optional[str] = None
    note: str = ""
    # ---- 导出侧（原「导出增强」）
    # `markers` 作用在哪个定位符填出来的表上；`apply` 是实现，写成 `模块:函数`
    # **而不是直接引函数**：这张表被 shared.doctypes 引用，直接 import 过去就成环。
    markers: Tuple[str, ...] = ()
    apply: str = ""
    enabled_by_default: bool = False

    @property
    def can_check(self) -> bool:
        return self.check_kind is not None

    @property
    def can_fix(self) -> bool:
        return self.fix_kind is not None

    @property
    def can_export(self) -> bool:
        return bool(self.apply)

    def apply_fn(self) -> Optional[Callable]:
        """取导出侧的实现。用到时才 import。"""
        if not self.apply:
            return None
        mod, _, fn = self.apply.partition(":")
        return getattr(import_module(mod), fn)


R = DOC_REPORT

RULES: Tuple[Rule, ...] = (
    # ---- 三处同源:需求表末列 ↔ 附表结果分析 ↔ 第一章条目
    Rule("narrative", "实测叙述三处不一致", (R,), "narrative", "narrative",
         note="以谁为准逐条选;只换叙述那一段,前后缀各留各的"),
    Rule("subject", "对应内容不一致", (R,), None, "subject",
         note="测试说明 + 满足对象 + 附表测试目标算一组"),
    Rule("name", "名称三处不一致", (R,), None, "name",
         note="需求第二列 ↔ 附表表号后的名称 ↔ 第一章冒号前"),
    Rule("goal", "测试目标与测试说明不一致", (R,), "goal", "goal"),
    Rule("chapter_line", "第一章缺条目", (R,), "chapter1", "chapter_line",
         note="克隆同节现成条目再改字;整节一条都没有时改走整段重建"),
    Rule("conclusion_block", "第一章整段重建", (R,), None, "conclusion_block",
         note="按第四章重建;有定位符就整体生成,没有就只补缺失分组"),
    Rule("result_backfill", "从附表补回需求测试结果", (R,), None, "result_backfill",
         note="仅限同节结构位置确定、名称和目标全等、结果分析不是复制正文的附表"),
    # ---- 编号与引用
    Rule("order", "编号与顺序", (R,), None, "order",
         note="同时统一需求引用与附表编号,所以与 table_ref 互斥"),
    Rule("table_ref", "表号引用", (R,), None, "table_ref"),
    Rule("table_title", "附表名字与需求的测试项目不一样", (R,), "table_title", None,
         note="改表名是正常操作(名字太长时会简写),所以只报提示级"),
    Rule("table_no", "表号对不上/多条需求指向同一张附表", (R,), "table_no", None,
         note="引用串了机器改不了:拿哪条需求去覆盖那张表都不对"),
    Rule("figure", "图号不连续", (R,), "figure_no", "figure_no",
         note="只查表内第二段连不连续;第一段口径在存档里本就不统一"),
    Rule("count", "需求条数与附表张数对不上", (R,), "count", None),
    Rule("orphan", "没人指向的附表", (R,), "orphan", None),
    Rule("blank", "附表还是空的", (R,), "blank", None,
         note="需求没填测试结果,导出的就是待人工填的空表——待办,不是错"),
    # ---- 结构与排版
    Rule("shell", "固定外壳", (R,), None, "shell",
         note="「测试详情见表N。」开头、「;满足…」结尾这类壳子"),
    Rule("marker", "残留定位符", (R,), "marker", "marker",
         note="`{{环境设备区}}` 是故意留的待办标记,列出来但默认不勾"),
    Rule("group_numbering", "第一章分组编号没连号", (R,),
         "group_numbering", "group_numbering",
         note="几个「产品质量-XX」抬头各挂各的编号定义,每段都从 (1) 重新数;"
              "统一挂到第一个那份就连上了。导出那条路天然是对的"),
    Rule("body_format", "正文字体与环境表配置列对齐", (R,), "body_format", None,
         note="**只报不勾**:宋体 + Times New Roman 是死的,没有'以谁为准'可选,"
              "所以做成检修落地与导出报告时顺手就做——这个开关只管要不要告诉你,"
              "不管做不做。判据写死在 shared/formatting/normalize,不进规则库:"
              "服务端导出时没有那个 sqlite,而导出的报告字体要对是两端都得成立的。"
              "从报告读入的附表原表不改;检修时认不出来源的附表也不改,会说明是哪几张"),
    Rule("numbering", "自动编号指不到定义", (R,), "numbering", None,
         note="XML 全对、Word 里就是不显示;要重建结构,机器不碰"),
    Rule("grid", "gridSpan 加总对不上", (R,), "grid", None,
         note="用户在 Word 里手工拆过合并单元格,先修好再谈别的"),
    # ---- 导出侧:填完一张表之后怎么排版(原「导出增强」)
    Rule("func_requirement_hierarchy", "功能需求表层级排版", ("report",),
         note="一级序号与测试项目加粗;有下级的行不写测试结果,"
              "并把它合并到行末(测试说明有内容从第 3 列起合并,没有从第 2 列起)",
         markers=("功能报告需求区",),
         apply="bizcore.shared.doctypes.hierarchy:apply_hierarchy",
         enabled_by_default=False),
)

_BY_NAME: Dict[str, Rule] = {r.name: r for r in RULES}


def by_name(name: str) -> Optional[Rule]:
    return _BY_NAME.get(name)


def for_doc_type(doc_type: str = "") -> List[Rule]:
    """挂在这种文档上的规则。`doc_types` 为空的一条(排版)对所有文档都成立。"""
    if not doc_type:
        return list(RULES)
    return [r for r in RULES if not r.doc_types or doc_type in r.doc_types]


def check_kinds(doc_type: str = "") -> List[str]:
    """会进体检的疑点 kind。"""
    return [r.check_kind for r in for_doc_type(doc_type) if r.can_check]


def fixed_check_kinds(doc_type: str = "") -> List[str]:
    """**已经变成修订项的那些疑点 kind** —— 检修要把它们从只读疑点里去掉,
    否则同一件事在界面上出现两遍(一条能勾的、一条只能看的)。"""
    return [r.check_kind for r in for_doc_type(doc_type)
            if r.can_check and r.can_fix]


def export_rules(doc_type: str = "") -> List[Rule]:
    """某种文档能用哪些导出规则(模版管理里列勾选项用这个)。"""
    return [r for r in for_doc_type(doc_type) if r.can_export]


def export_rules_for_marker(marker: str, enabled: List[str]) -> List[Rule]:
    """填某个定位符时该跑哪些导出规则。

    **只按 enabled 过滤,不再查 doc_type**:模版存的就是它自己类型下勾的那些,
    到这一步类型已经用过了。库里存着程序不认识的名字(降级用旧程序打开新库)
    一律忽略,不报错——排版没做与文档不对是两回事。
    """
    names = set(enabled or [])
    return [r for r in RULES
            if r.can_export and r.name in names and marker in r.markers]


def catalog(doc_type: str = "") -> List[Dict[str, object]]:
    """给界面看的规则清单。"""
    return [{
        "name": r.name,
        "title": r.title,
        "doc_types": list(r.doc_types),
        "check": r.can_check,
        "fix": r.can_fix,
        "export": r.can_export,
        "markers": list(r.markers),
        "enabled_by_default": r.enabled_by_default,
        "note": r.note,
    } for r in for_doc_type(doc_type)]
