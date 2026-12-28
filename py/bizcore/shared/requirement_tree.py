"""需求类型的归一，和一份报告里需求的上下级：素材（附表、用例、缺陷、录像）挂到了哪一层。

只做判断，不读写数据库。``needs`` 的每一项要有 ``requirement_uid``、``requirement_type``、
``requirement_seq``、``requirement_description`` 四个属性。
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional


def canonical_type(requirement_type: Any) -> str:
    """把用户输入/前端传入的类型名收成桶名。

    "性能"/"性能效率" 归一成 "性能"，"功能性" 归一成 "功能"——与技术指标
    永远并进"功能性"是两回事，这里只管需求类别本身的别名去重。
    """
    value = str(requirement_type or "").strip()
    if value in {"性能", "性能效率"}:
        return "性能"
    if value == "功能性":
        return "功能"
    return value


def type_aliases(requirement_type: Any) -> tuple[str, ...]:
    """一个桶名对应库里可能出现的全部拼法，查询时用 `in_()` 一起带上。"""
    value = canonical_type(requirement_type)
    if value == "性能":
        return ("性能", "性能效率")
    if value == "功能":
        return ("功能", "功能性")
    return (value,)


# -------------------------------------------------------------------- 挂到哪层
#
# 素材（附表、用例、测试记录、缺陷、录像）挂到哪一层不另存，看指向的需求现算。
# 后端和界面都只认这里算出来的结果。模块就是有下级的需求；自己又有说明的模块可以
# 「就是它」（默认）或「待细分」，只有这一种要看 `requirement_pending`。

UNLINKED, ON_REPORT, ON_MODULE, ON_NEED = "未挂", "已挂报告", "已挂模块", "已挂需求"


class NeedTree:
    """一份报告的需求层级：同类型里序号以「它.」开头的是它的下级。"""

    def __init__(self, needs: Iterable):
        self.needs = list(needs)
        self.by_uid = {n.requirement_uid: n for n in self.needs if n.requirement_uid}
        self._places: Dict[tuple, list] = {}
        self._modules = set()
        for need in self.needs:
            kind, seq = self._place(need)
            if seq:
                self._places.setdefault((kind, seq), []).append(need)
        for need in self.needs:
            kind, seq = self._place(need)
            self._modules.update((kind, p) for p in self._prefixes(seq) if (kind, p) in self._places)

    @staticmethod
    def _place(need) -> tuple:
        return canonical_type(need.requirement_type), (need.requirement_seq or "").strip()

    @staticmethod
    def _prefixes(seq: str) -> List[str]:
        """``1.2.3`` 的上级序号，从近到远：``1.2``、``1``。"""
        parts = seq.split(".")
        return [".".join(parts[:i]) for i in range(len(parts) - 1, 0, -1)]

    def is_module(self, uid: str) -> bool:
        need = self.by_uid.get(uid)
        return need is not None and self._place(need) in self._modules

    def can_pend(self, uid: str) -> bool:
        """既有下级、自己又有说明：由用户决定是「就是它」还是「待细分」。"""
        return self.is_module(uid) and bool((self.by_uid[uid].requirement_description or "").strip())

    def state(self, project_code: str, uid: Optional[str], pending: Any = False) -> str:
        if not project_code:
            return UNLINKED
        if uid not in self.by_uid:                  # 没挂需求，或那条需求已经删了
            return ON_REPORT
        if self.is_module(uid) and (pending or not self.can_pend(uid)):
            return ON_MODULE
        return ON_NEED

    def parents(self, uid: str) -> list:
        """最近一层上级。序号重复时给出全部同号的，由调用方请用户选。"""
        need = self.by_uid.get(uid)
        if need is None:
            return []
        kind, seq = self._place(need)
        for prefix in self._prefixes(seq):
            if (kind, prefix) in self._places:
                return self._places[(kind, prefix)]
        return []
