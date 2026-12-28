"""素材挂到了哪一层：看指向的需求现算。"""

from types import SimpleNamespace

from bizcore.shared.requirement_tree import (ON_MODULE, ON_NEED, ON_REPORT, UNLINKED, NeedTree, canonical_type,
                                             type_aliases)


def _need(uid, kind, seq, desc=""):
    return SimpleNamespace(requirement_uid=uid, requirement_type=kind, requirement_seq=seq,
                           requirement_description=desc)


TREE = NeedTree([_need("m", "性能", "1", "模块自己的说明"), _need("m1", "性能效率", "1.1", "子项"),
                 _need("e", "性能", "2"), _need("e1", "性能", "2.1", "子项"), _need("leaf", "性能", "3", "叶子"),
                 _need("f", "功能", "3"), _need("f1", "功能", "3.1", "子项"), _need("far", "功能", "3.4.1", "缺上级标题"),
                 _need("none", "性能", None, "没有序号")])


def test_state():
    assert TREE.state("", "leaf") == UNLINKED
    assert TREE.state("P", None) == TREE.state("P", "gone") == ON_REPORT
    assert TREE.state("P", "leaf") == TREE.state("P", "none") == ON_NEED
    assert TREE.state("P", "leaf", 1) == ON_NEED            # 没有下级的，标了待细分也不算模块
    assert TREE.state("P", "m") == ON_NEED and TREE.state("P", "m", 1) == ON_MODULE
    assert TREE.state("P", "e") == ON_MODULE


def test_parents():
    uids = lambda uid: [n.requirement_uid for n in TREE.parents(uid)]
    assert uids("m1") == ["m"] and uids("leaf") == uids("none") == uids("gone") == []
    assert uids("far") == ["f"]                             # 缺 3.4，就近退到 3
    twice = NeedTree([_need("a", "功能", "1"), _need("b", "功能", "1"), _need("c", "功能", "1.1")])
    assert [n.requirement_uid for n in twice.parents("c")] == ["a", "b"]


def test_types():
    assert canonical_type("性能效率") == "性能" and canonical_type(" 功能性 ") == "功能" and canonical_type(None) == ""
    assert type_aliases("性能效率") == ("性能", "性能效率") and type_aliases("其他") == ("其他",)
