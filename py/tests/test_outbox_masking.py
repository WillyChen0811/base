"""pybase.outbox.masking：区间合并、标签分配、复查与还原（xxyi PLAN-outbox-mask.md 第 3、4 节与第 5 节第 5 条）。

只用合成假数据：人名、单位、编号、号码都是虚构的；识别器是替身函数，不碰任何模型。
"""
from __future__ import annotations

import traceback

import pytest

from pybase.outbox import masking
from pybase.outbox.checks import PROMPT_MAX
from pybase.outbox.masking import (KIND_CODES, KINDS, MASK_MARK, TAG_RE, TEXT_MAX, Entity, MaskError, Plan, Rule,
                                   prepare, restore, verify)

# 测试自带的合成规则（真实规则由调用方给，base 不带缺省）
PHONE = Rule("手机", r"(?<!\d)1[3-9]\d{9}(?!\d)")
CONTACT = Rule("人名", r"(?:姓名|联系人)[:：]([\u4e00-\u9fff]{2,4})(?![\u4e00-\u9fff])", group=1)
CODE = Rule("编号", r"ZX\d{6}")
HOME = Rule("用户名", r"/home/([^/\s]+)/", group=1)
M = MASK_MARK


def none(_text):
    return ()


class Recorder:
    """识别器替身：记下收到的文字，回给定的候选。"""

    def __init__(self, *entities):
        self.entities = tuple(entities)
        self.views = []

    def __call__(self, text):
        self.views.append(text)
        return self.entities


CODE_KIND = {c: k for k, c in KIND_CODES.items()}


def kind(tag):
    """标签的中文类别：新标签的类别段是 ASCII 码，旧标签是中文类别。"""
    seg = TAG_RE.fullmatch(tag).group(1)
    return CODE_KIND.get(seg, seg)


def seg_of(tag):
    return TAG_RE.fullmatch(tag).group(1)


def back(plan):
    return {t: r for r, t in plan.used}


def code_of(fn, *a, **kw):
    with pytest.raises(MaskError) as ei:
        fn(*a, **kw)
    return ei.value.code


# ---- 设计稿第 6 节 A 包的四个测试 ----

def test_mask_overlap_repeat_and_roundtrip():
    names = frozenset({"星河甲", "甲工坊", "月岚", "月岚丁", "13912345678", "啦啦"})
    rules = (PHONE, CONTACT, CODE)
    text = ("🙂星河甲工坊🎉与月岚丁合作；联系人：虞小禾，电话13912345678。\n"
            "虞小禾再次出现🙂编号ZX123456ZX654321，啦啦啦！月岚丁")
    det = Recorder()
    plan = prepare(text, names=names, rules=rules, known={}, detect=det)

    # 第二遍只看到临时标记：交叉（星河甲∩甲工坊）、嵌套（月岚⊂月岚丁）、重叠的同串（啦啦×2）各只占一个标记，相邻的编号分开
    assert det.views == ["🙂" + M + "🎉与" + M + "合作；联系人：" + M + "，电话" + M + "。\n"
                         + M + "再次出现🙂编号" + M + M + "，" + M + "！" + M]

    T = dict(plan.used)
    assert [r for r, _t in plan.used] == ["星河甲工坊", "月岚丁", "虞小禾", "13912345678", "ZX123456", "ZX654321", "啦啦啦"]
    assert plan.masked == ("🙂" + T["星河甲工坊"] + "🎉与" + T["月岚丁"] + "合作；联系人：" + T["虞小禾"] + "，电话"
                           + T["13912345678"] + "。\n" + T["虞小禾"] + "再次出现🙂编号" + T["ZX123456"] + T["ZX654321"]
                           + "，" + T["啦啦啦"] + "！" + T["月岚丁"])
    assert {r: kind(t) for r, t in plan.used} == {
        "星河甲工坊": "组合",          # 交叉且无一处完整覆盖
        "月岚丁": "名单",              # 嵌套：外层完整覆盖
        "虞小禾": "人名",              # 字段后的值，第二处无字段名也换成同一标签
        "13912345678": "手机",         # 同长：结构化规则优先于名单
        "ZX123456": "编号", "ZX654321": "编号",
        "啦啦啦": "组合",
    }
    assert plan.counts == {"组合": 2, "名单": 2, "人名": 2, "手机": 1, "编号": 2}
    assert len(set(T.values())) == len(T)
    assert all(seg_of(t) == KIND_CODES[kind(t)] for t in T.values())       # 新标签类别段用 ASCII 码
    assert {"星河甲", "甲工坊", "月岚", "月岚丁", "啦啦", "虞小禾", "13912345678", "ZX123456", "ZX654321",
            "星河甲工坊", "啦啦啦"} <= plan.forbidden

    # 反向逐字一致；复查通过
    assert restore(plan.masked, back(plan)) == (text, 0)
    verify(plan.masked, names=names, rules=rules, forbidden=plan.forbidden)


def test_mask_known_survives_detector_miss():
    names = frozenset({"星河甲"})
    first = Recorder(Entity("人名", "虞小禾"), Entity("单位", "纸月社"))
    p1 = prepare("请把资料转给虞小禾，抄送纸月社。", names=names, rules=(CONTACT,), known={}, detect=first)
    known = dict(p1.used)
    assert {r: kind(t) for r, t in known.items()} == {"虞小禾": "人名", "纸月社": "单位"}

    # 下一轮识别器什么都没回（空数组），已知原值照样按原标签遮住；识别器看不到已命中的原值
    miss = Recorder()
    text = "虞小禾说纸月社的星河甲已经确认，虞小禾明天到。"
    p2 = prepare(text, names=names, rules=(CONTACT,), known=known, detect=miss)
    assert miss.views == [M + "说" + M + "的" + M + "已经确认，" + M + "明天到。"]
    for secret in ("虞小禾", "纸月社", "星河甲"):
        assert secret not in miss.views[0]
    T = dict(p2.used)
    assert T["虞小禾"] == known["虞小禾"] and T["纸月社"] == known["纸月社"]
    assert T["星河甲"] not in known.values() and kind(T["星河甲"]) == "名单"
    assert p2.masked == T["虞小禾"] + "说" + T["纸月社"] + "的" + T["星河甲"] + "已经确认，" + T["虞小禾"] + "明天到。"
    assert p2.counts == {"人名": 2, "单位": 1, "名单": 1}
    assert {"虞小禾", "纸月社", "星河甲"} <= p2.forbidden
    assert restore(p2.masked, back(p2)) == (text, 0)

    # 类别不漂移：这一轮规则把它当人名，仍复用原来的单位标签
    p3 = prepare("联系人：纸月社", names=names, rules=(CONTACT,), known=known, detect=none)
    assert dict(p3.used) == {"纸月社": known["纸月社"]} and p3.counts == {"单位": 1}

    # 识别器回一个只在已遮盖处出现的值（它本看不到）不算数，整条拒绝；更不能借此撤销首遍命中
    assert code_of(prepare, text, names=names, rules=(CONTACT,), known=known,
                   detect=Recorder(Entity("人名", "虞小禾"))) == "detector_failed"


def test_mask_rejects_spoof_residue_and_collision(monkeypatch):
    # 输入限制：空白、NUL、超长、保留前缀、临时标记、孤立代理、非串 → bad_input，识别器一次都不调
    det = Recorder()
    for bad in ("", "  \n\u3000\t", "前\x00后", "字" * (TEXT_MAX + 1), "看<OB:人名:0123456789abcdef>",
                "半个<OB:", "里面有" + MASK_MARK, "坏\ud800码", b"bytes", None):
        assert code_of(prepare, bad, names=frozenset(), rules=(), known={}, detect=det) == "bad_input"
    assert det.views == []
    assert prepare("字" * TEXT_MAX, names=frozenset(), rules=(), known={}, detect=none).masked == "字" * TEXT_MAX

    # 复查：标签外的残留、坏标签、临时标记、标签撞名单都拒；只跳过完整标签，两侧文字照查
    tag = "<OB:人名:9f32ab17c4d2e081>"

    def v(masked, *, names=frozenset(), rules=(), forbidden=()):
        return code_of(verify, masked, names=names, rules=rules, forbidden=forbidden)

    assert v(tag + "虞小禾", forbidden={"虞小禾"}) == "residual"
    assert v(tag + "13912345678", rules=(PHONE,)) == "residual"
    assert v("13912345678" + tag, rules=(PHONE,)) == "residual"
    verify("前<OB:人名:a13912345678abcd>后", names=frozenset(), rules=(PHONE,), forbidden=())   # 标签里的不算
    verify("前<OB:PER:a13912345678abcd>后", names=frozenset(), rules=(PHONE,), forbidden=())   # 新旧两种都认
    verify("前" + tag + "后", names=frozenset({"星河甲"}), rules=(PHONE,), forbidden=["虞小禾"])
    for broken in ("<OB:人名:9f32ab17c4d2e08>", "<OB:秘密:9f32ab17c4d2e081>", "<OB:人名:9F32AB17C4D2E081>",
                   "前<OB:后", "<OB:XYZ:9f32ab17c4d2e081>", "<OB:per:9f32ab17c4d2e081>"):
        assert v(broken) == "residual"
    assert v("前" + MASK_MARK + "后") == "residual"
    assert v("前" + tag + "后", names=frozenset({"c4d2e0"})) == "residual"            # 标签撞名单
    assert v("前" + tag + "后", names=frozenset({"后"})) == "residual"
    assert v("字" * (PROMPT_MAX + 1)) == "bad_input"
    assert v("  ") == "bad_input"

    # 标签固定部分撞名单：重取也躲不开 → residual；复用的旧标签撞上新名单 → residual
    assert code_of(prepare, "联系人：虞小禾。", names=frozenset({"OB:PER"}), rules=(CONTACT,), known={},
                   detect=none) == "residual"
    old = {"虞小禾": "<OB:人名:00000000000000aa>"}
    assert code_of(prepare, "虞小禾到了", names=frozenset({"000000aa"}), rules=(), known=old,
                   detect=none) == "residual"

    # 随机数碰撞重取：撞本会话旧标签、标签里含名单串、撞本次已发的，都重取
    draws = iter(["00000000000000aa", "000000beef000000", "1111111111111111", "1111111111111111",
                  "2222222222222222"])

    def fake_hex(n):
        assert n == 8
        return next(draws)

    monkeypatch.setattr(masking.secrets, "token_hex", fake_hex)
    plan = prepare("虞小禾和星河甲去纸月社", names=frozenset({"beef", "星河甲"}), rules=(), known=old,
                   detect=Recorder(Entity("单位", "纸月社")))
    assert dict(plan.used) == {"虞小禾": "<OB:人名:00000000000000aa>", "星河甲": "<OB:LST:1111111111111111>",
                               "纸月社": "<OB:ORG:2222222222222222>"}
    monkeypatch.setattr(masking.secrets, "token_hex", lambda n: "00000000000000aa")
    assert code_of(prepare, "星河甲", names=frozenset({"星河甲"}), rules=(), known=old,
                   detect=none) == "unavailable"


def test_restore_exact_once_and_no_repr_leak():
    tA, tB, tC = "<OB:人名:aaaaaaaaaaaaaaa1>", "<OB:单位:bbbbbbbbbbbbbbb2>", "<OB:人名:ccccccccccccccc3>"
    stranger = "<OB:人名:ffffffffffffffff>"
    allowed = {tA: "虞小禾", tB: "见" + tC, tC: "假秘密值"}
    tail = "；坏的<OB:人名:abc>、<OB:人名:AAAAAAAAAAAAAAA1>、<OB:人名:aaaaaaaaaaaaaaa1"
    reply = tA + "和" + tA + "去" + tB + "；" + stranger + "、" + stranger + tail
    # 单次回填：换进去的文字不再扫；未知标签原样保留并计数；改坏的原样保留不计数
    assert restore(reply, allowed) == ("虞小禾和虞小禾去见" + tC + "；" + stranger + "、" + stranger + tail, 2)
    assert restore("", {}) == ("", 0)
    assert restore("没有标签", allowed) == ("没有标签", 0)
    assert restore(tA, {}) == (tA, 1)
    assert code_of(restore, None, {}) == "bad_input"
    assert code_of(restore, tA, {tA: 1}) == "bad_input"

    # Plan / Entity 的 repr 不含原值
    secrets_ = ("虞小禾", "13912345678")
    text = "联系人：虞小禾，电话13912345678"
    plan = prepare(text, names=frozenset({"星河甲"}), rules=(CONTACT, PHONE), known={}, detect=none)
    assert isinstance(plan, Plan)
    for s in (repr(plan), str(plan), repr(Entity("人名", "虞小禾"))):
        for secret in secrets_:
            assert secret not in s
    assert "<OB:" not in repr(plan)

    # 识别器、判定函数的异常带着原文：外面只看到固定码，不挂原异常
    def leaky_detect(_t):
        raise RuntimeError("泄露 " + "、".join(secrets_))

    def leaky_accept(_s):
        raise RuntimeError("泄露 " + "、".join(secrets_))

    cases = [
        (dict(rules=(), detect=leaky_detect), "detector_failed"),
        (dict(rules=(Rule("手机", PHONE.pattern, accept=leaky_accept),), detect=none), "gate_unavailable"),
        (dict(rules=(), detect=Recorder(Entity("人名", "".join(secrets_)))), "detector_failed"),   # 编造
    ]
    for kw, want in cases:
        with pytest.raises(MaskError) as ei:
            prepare(text, names=frozenset({"星河甲"}), known={}, **kw)
        e = ei.value
        assert e.code == want and e.args == (want,)
        assert e.__cause__ is None and e.__context__ is None
        shown = "".join(traceback.format_exception(type(e), e, e.__traceback__)) + repr(e) + str(e)
        for secret in secrets_:
            assert secret not in shown


# ---- 补充 ----

def test_mask_field_value_found_everywhere():
    """字段后取到的值（人名、单位、用户名等）全文逐字找全：第二处没有字段名也换成同一标签。"""
    text = "联系人：虞小禾。会上虞小禾发言，路径 /home/虚构用户/文档 归 虚构用户 本人"
    plan = prepare(text, names=frozenset({"星河甲"}), rules=(CONTACT, HOME), known={}, detect=none)
    T = dict(plan.used)
    assert plan.masked == ("联系人：" + T["虞小禾"] + "。会上" + T["虞小禾"] + "发言，路径 /home/" + T["虚构用户"]
                           + "/文档 归 " + T["虚构用户"] + " 本人")
    assert kind(T["虞小禾"]) == "人名" and kind(T["虚构用户"]) == "用户名"
    assert plan.counts == {"人名": 2, "用户名": 2}


def test_mask_detector_candidates_strict():
    text = "阿禾和禾苗都在纸月社，纸月社🙂阿禾"
    names = frozenset({"禾苗"})
    det = Recorder(Entity("人名", "阿禾"), Entity("单位", "纸月社"), Entity("单位", "月社"), Entity("人名", "阿禾"))
    plan = prepare(text, names=names, rules=(), known={}, detect=det)
    assert det.views == ["阿禾和" + M + "都在纸月社，纸月社🙂阿禾"]
    T = dict(plan.used)
    assert plan.masked == T["阿禾"] + "和" + T["禾苗"] + "都在" + T["纸月社"] + "，" + T["纸月社"] + "🙂" + T["阿禾"]
    assert plan.counts == {"人名": 2, "名单": 1, "单位": 2}
    assert {"阿禾", "纸月社", "月社"} <= plan.forbidden
    assert restore(plan.masked, back(plan)) == (text, 0)
    # 列表也收
    assert prepare(text, names=names, rules=(), known={}, detect=lambda _t: [Entity("人名", "阿禾")]).counts == \
        {"人名": 2, "名单": 1}

    bad = [
        lambda _t: None,
        lambda _t: "阿禾",
        lambda _t: ({"kind": "人名", "value": "阿禾"},),
        lambda _t: (Entity("组合", "阿禾"),),
        lambda _t: (Entity("职务", "阿禾"),),
        lambda _t: (Entity("人名", ""),),
        lambda _t: (Entity("人名", " 阿禾"),),
        lambda _t: (Entity("人名", "纸月社"), Entity("单位", "纸月社")),        # 同值异类
        lambda _t: (Entity("人名", "和禾"),),                                  # 跨标记
        lambda _t: (Entity("人名", "和" + M + "都"),),
        lambda _t: (Entity("人名", "禾苗"),),                                  # 只在已遮盖处
        lambda _t: (Entity("人名", "虚构不存在"),),                            # 编造
    ]
    for d in bad:
        assert code_of(prepare, text, names=names, rules=(), known={}, detect=d) == "detector_failed"


def test_mask_settle_new_boundary():
    """遮掉前一段后，后一段在新边界上成了规则命中：准备时就补遮，复查一定过。"""
    plan = prepare("甲113800001111结束", names=frozenset({"甲1"}), rules=(PHONE,), known={}, detect=none)
    T = dict(plan.used)
    assert plan.masked == T["甲1"] + T["13800001111"] + "结束"
    assert kind(T["13800001111"]) == "手机"


def test_mask_accept_and_config_errors():
    odd7 = Rule("编号", r"[A-Z]{2}\d+", accept=lambda s: s.endswith("7"))
    plan = prepare("AB17 与 AB18", names=frozenset(), rules=(odd7,), known={}, detect=none)
    assert plan.masked == dict(plan.used)["AB17"] + " 与 AB18"
    verify(plan.masked, names=frozenset(), rules=(odd7,), forbidden=plan.forbidden)
    # 零宽匹配不算命中
    assert prepare("ZX123456", names=frozenset(), rules=(Rule("编号", r"(?=ZX)"),), known={},
                   detect=none).masked == "ZX123456"

    for rules in ((Rule("秘密类", "x"),), (Rule("编号", "("),), (Rule("编号", "a", group=2),), ("not a rule",),
                  [Rule("编号", "")]):
        assert code_of(prepare, "随便一句", names=frozenset(), rules=rules, known={}, detect=none) == "gate_unavailable"
    for names in ("星河甲", frozenset({1}), None):
        assert code_of(prepare, "随便一句", names=names, rules=(), known={}, detect=none) == "gate_unavailable"
    for known in ({"虞小禾": "坏标签"}, {"甲": "<OB:人名:0000000000000001>", "乙": "<OB:人名:0000000000000001>"},
                  {"甲": "<OB:人名:0000000000000001>", "乙": "<OB:单位:0000000000000001>"},
                  {"甲": "<OB:秘密:0000000000000001>"}, [("甲", "<OB:人名:0000000000000001>")]):
        assert code_of(prepare, "随便一句", names=frozenset(), rules=(), known=known, detect=none) == "bad_input"
    assert code_of(verify, "随便一句", names=frozenset(), rules=(), forbidden="甲") == "bad_input"


def test_mask_kind_words_in_names_pass():
    """名单里有「单位」「手机」「用户」「人名」等类别词：新标签类别段是 ASCII 码，不会因此撞名单，照常能发。"""
    names = frozenset(set(KINDS) | {"用户", "星河甲"})
    text = "联系人：虞小禾，电话13912345678，路径 /home/虚构用户/文档，抄送纸月社，另有星河甲。"
    plan = prepare(text, names=names, rules=(CONTACT, PHONE, HOME), known={},
                   detect=Recorder(Entity("单位", "纸月社")))
    T = dict(plan.used)
    assert {r: kind(t) for r, t in T.items()} == {"虞小禾": "人名", "13912345678": "手机", "虚构用户": "用户名",
                                                  "纸月社": "单位", "星河甲": "名单"}
    assert plan.counts == {"人名": 1, "手机": 1, "用户名": 1, "单位": 1, "名单": 1}
    verify(plan.masked, names=names, rules=(CONTACT, PHONE, HOME), forbidden=plan.forbidden)
    assert restore(plan.masked, back(plan)) == (text, 0)


def test_mask_old_chinese_tags_reused_and_restored():
    """早先按中文类别写的旧标签照认：复用原标签、计数归回中文类别、复查跳过、能还原；新值用新码。"""
    old = {"虞小禾": "<OB:人名:00000000000000aa>", "纸月社": "<OB:单位:00000000000000bb>"}
    text = "虞小禾去纸月社见星河甲"
    plan = prepare(text, names=frozenset({"星河甲"}), rules=(), known=old, detect=none)
    T = dict(plan.used)
    assert T["虞小禾"] == old["虞小禾"] and T["纸月社"] == old["纸月社"]
    assert seg_of(T["星河甲"]) == "LST"
    assert plan.counts == {"人名": 1, "单位": 1, "名单": 1}
    assert plan.masked == old["虞小禾"] + "去" + old["纸月社"] + "见" + T["星河甲"]
    verify(plan.masked, names=frozenset({"星河甲"}), rules=(), forbidden=plan.forbidden)
    assert restore(plan.masked, back(plan)) == (text, 0)
    # 新旧标签混在同一会话的对照里也收；旧标签随机尾撞上新名单仍拒（不改历史映射）
    mixed = dict(old, 星河甲=T["星河甲"])
    assert dict(prepare(text, names=frozenset({"星河甲"}), rules=(), known=mixed, detect=none).used) == mixed
    assert code_of(prepare, text, names=frozenset({"星河甲", "000000bb"}), rules=(), known=old,
                   detect=none) == "residual"
