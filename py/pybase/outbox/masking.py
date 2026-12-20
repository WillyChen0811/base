"""可还原占位：把要发给云端的一段文字里的敏感值换成稳定标签，回复回来在本地还原（xxyi PLAN-outbox-mask.md 第 3、4 节）。

只做通用的区间与标签处理，零第三方依赖、不带任何项目相关的缺省（规则、名单、识别器都由调用方给）：

- :func:`prepare`：名单 + 规则先扫（第一遍），把已覆盖的区间临时换成 :data:`MASK_MARK` 交 ``detect`` 补候选（第二遍），
  合并区间后一次拼成带标签的正文；已知原值复用原标签。
- :func:`verify`：对最终正文复查（名单、规则、已知原值与当次原值），有残留抛 ``MaskError("residual")``。
- :func:`restore`：按给定的标签 → 原值表单次精确替换，未知标签原样保留并计数。

标签形如 ``<OB:PER:9f32ab17c4d2e081>``：类别段是 :data:`KIND_CODES` 里该类别的大写 ASCII 码（不用中文类别词，
免得名单里有「单位」「人名」这类词时每个标签都撞名单），尾部 ``secrets.token_hex(8)``。
早先按中文类别写的旧标签（``<OB:人名:…>``）照认：可复用、可还原、复查时当标签跳过。
对照表、原值不打印、不写日志，异常只带固定的 ``code``。

区间算法（PLAN 4.1–4.3）：

1. 第一遍：名单串、已知原值逐字找全文所有出现（含重叠）；规则对原文 finditer 取非空捕获组；规则命中的每个原值再逐字
   找全文同串（第二处没有字段名也遮住）。
2. 合并：按起点升序、终点降序排，严格相交取并集，相邻分开。有区间正好覆盖整个并集时取它的类别（规则 > 名单/已知 >
   识别器，同级按规则顺序），没有就记「组合」。
3. 补扫：合并后对每段未遮盖的文字（单独当一个串）再跑一遍规则，命中的加进来再合并，直到不再有新命中——这样复查
   （:func:`verify` 对标签外的文字单独跑规则）一定过得了，不会出现「遮掉前一段后，后一段在新边界上变成命中」的残留。
4. 第二遍：已覆盖区间各换成一个 :data:`MASK_MARK` 交 ``detect``（只调一次）；候选只在未遮盖片段里逐字找全，
   不能跨标记，找不到即视为编造，整条拒绝；候选只能新增区间，撤销不了第一遍的命中。之后再做一次第 3 步。
5. 标签：按最终区间的精确原串分配；已知原值复用原标签（类别不漂移），新值随机取、与已有标签或名单相撞就重取。
"""
from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field
from typing import Callable, Dict, FrozenSet, Iterable, List, Optional, Sequence, Set, Tuple

from .checks import PROMPT_MAX
from .gate import hits_in

TAG_PREFIX = "<OB:"
TAG_RE = re.compile(r"<OB:([^:<>\s]{1,8}):([0-9a-f]{16})>")
MASK_MARK = "【已遮盖】"
TEXT_MAX = 4096                     # 输入上限（Unicode 码点）
KINDS = ("名单", "编号", "手机", "证件", "邮箱", "IP", "用户名", "人名", "单位", "组合")
ERROR_CODES = ("bad_input", "gate_unavailable", "detector_failed", "residual", "stale", "unavailable")
# 新标签类别段用的码（类别 → 码，一一对应）；计数、规则、识别器仍用中文类别
KIND_CODES: Dict[str, str] = {"名单": "LST", "编号": "COD", "手机": "TEL", "证件": "IDN", "邮箱": "EML", "IP": "IP",
                              "用户名": "USR", "人名": "PER", "单位": "ORG", "组合": "MIX"}


class MaskError(ValueError):
    """脱敏流程拒绝：``code`` 是 :data:`ERROR_CODES` 之一，不带任何动态信息（不含原文、命中、路径）。"""

    def __init__(self, code: str):
        if code not in ERROR_CODES:
            code = "unavailable"
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Rule:
    """一条程序规则：``pattern`` 正则对原文 finditer，取第 ``group`` 组的区间；给了 ``accept`` 时只收它判真的串。"""
    kind: str
    pattern: str
    group: int = 0
    accept: Optional[Callable[[str], bool]] = field(default=None, compare=False)


@dataclass(frozen=True)
class Entity:
    """识别器（第二遍）给的候选：类别 + 逐字原文。"""
    kind: str
    value: str = field(repr=False)


@dataclass(frozen=True)
class Plan:
    """一次准备的结果。``used``：本次实际用到的去重 (原值, 完整标签)，含复用的；``forbidden``：复查用的原值并集（只在内存）。"""
    masked: str = field(repr=False)
    used: Tuple[Tuple[str, str], ...] = field(repr=False)
    counts: Dict[str, int]
    forbidden: FrozenSet[str] = field(repr=False)


# ---- 内部：区间 = (起, 止, 优先级, 同级次序, 类别)；坐标是原文的码点下标 ----

_P_RULE, _P_LITERAL, _P_DETECT = 0, 1, 2        # 同一区间被几处完整覆盖时，数小的类别优先
_COMBO = "组合"
_DETECT_KINDS = frozenset(k for k in KINDS if k != _COMBO)
_TOKEN_TRIES = 64
_SEG_KIND = {**{k: k for k in KINDS}, **{c: k for k, c in KIND_CODES.items()}}   # 标签类别段 → 类别（新码、旧中文都认）
_TAG_LEN = len(TAG_PREFIX) + max(len(s) for s in _SEG_KIND) + 1 + 16 + 1   # 最长标签的码点数

_Span = Tuple[int, int, int, int, str]
_Compiled = Tuple["re.Pattern[str]", int, Optional[Callable[[str], bool]], str, int]


def _fail(code: str) -> MaskError:
    """新建一个干净的错误（都在 except 块外抛、``from None``，不挂原异常，免得把原文带出去）。"""
    return MaskError(code)


def _utf8_ok(s: str) -> bool:
    try:
        s.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _check_text(text) -> None:
    """第 2 节的文本限制：非串、空白、NUL、孤立代理、超过 TEXT_MAX、含保留前缀或临时标记 → bad_input。"""
    if (not isinstance(text, str) or not text.strip() or "\x00" in text or len(text) > TEXT_MAX
            or TAG_PREFIX in text or MASK_MARK in text or not _utf8_ok(text)):
        raise _fail("bad_input") from None


def _names(names) -> Tuple[str, ...]:
    """名单：一组非空串（空串忽略）；不是一组串 → gate_unavailable（来源不对，不放行）。"""
    if isinstance(names, (str, bytes)) or not isinstance(names, (frozenset, set, tuple, list)):
        raise _fail("gate_unavailable") from None
    out = set()
    for n in names:
        if not isinstance(n, str):
            raise _fail("gate_unavailable") from None
        if n:
            out.add(n)
    return tuple(sorted(out))


def _compile(rules) -> List[_Compiled]:
    """规则编译与检查；类别不在 KINDS、正则错、组号越界 → gate_unavailable（配置错不放行）。"""
    if not isinstance(rules, (tuple, list)):
        raise _fail("gate_unavailable") from None
    out: List[_Compiled] = []
    for i, r in enumerate(rules):
        if (not isinstance(r, Rule) or r.kind not in KINDS or not isinstance(r.pattern, str) or not r.pattern
                or not isinstance(r.group, int) or isinstance(r.group, bool) or r.group < 0
                or (r.accept is not None and not callable(r.accept))):
            raise _fail("gate_unavailable") from None
        rx = None
        try:
            rx = re.compile(r.pattern)
        except Exception:                               # noqa: BLE001  re.error、OverflowError、RecursionError 等
            pass
        if rx is None or r.group > rx.groups:
            raise _fail("gate_unavailable") from None
        out.append((rx, r.group, r.accept, r.kind, i))
    return out


def _accepts(accept: Callable[[str], bool], raw: str) -> bool:
    ok, broken = False, False
    try:
        ok = bool(accept(raw))
    except Exception:                                   # noqa: BLE001  判定函数出错按配置错处理
        broken = True
    if broken:
        raise _fail("gate_unavailable") from None
    return ok


def _rule_hits(s: str, base: int, compiled: Sequence[_Compiled]) -> List[_Span]:
    """各规则在 s 里的非空命中，坐标加 base 换回原文。"""
    out: List[_Span] = []
    for rx, group, accept, kind, order in compiled:
        for m in rx.finditer(s):
            a, b = m.span(group)
            if a < 0 or b <= a:                         # 组没参与匹配或空串：不算
                continue
            if accept is not None and not _accepts(accept, s[a:b]):
                continue
            out.append((base + a, base + b, _P_RULE, order, kind))
    return out


def _occurrences(text: str, value: str, lo: int = 0, hi: Optional[int] = None):
    """value 完整落在 text[lo:hi] 里的每个起点（含重叠）。"""
    if hi is None:
        hi = len(text)
    i = text.find(value, lo, hi)
    while i >= 0:
        yield i
        i = text.find(value, i + 1, hi)


def _close(text: str, spans: Set[_Span], hits: Iterable[_Span]) -> None:
    """规则命中的原值再逐字找全文同串，同类别、同优先级加进 spans（PLAN 4.1：第二处没有字段名也要遮住）。"""
    for raw, prio, order, kind in {(text[s:e], p, o, k) for s, e, p, o, k in hits}:
        for i in _occurrences(text, raw):
            spans.add((i, i + len(raw), prio, order, kind))


def _merge(spans: Iterable[_Span]) -> List[Tuple[int, int, str]]:
    """合并成不相交的 (起, 止, 类别)，按原文顺序：严格相交取并集，相邻分开；完整覆盖并集的区间里按优先级取类别，没有就是组合。"""
    order = sorted(set(spans), key=lambda x: (x[0], -x[1], x[2], x[3], x[4]))
    out: List[Tuple[int, int, str]] = []
    i = 0
    while i < len(order):
        s, e = order[i][0], order[i][1]
        j = i + 1
        while j < len(order) and order[j][0] < e:
            e = max(e, order[j][1])
            j += 1
        full = [g for g in order[i:j] if g[0] == s and g[1] == e]
        out.append((s, e, min(full, key=lambda g: (g[2], g[3], g[4]))[4] if full else _COMBO))
        i = j
    return out


def _gaps(n: int, merged: Sequence[Tuple[int, int, str]]) -> List[Tuple[int, int]]:
    """合并后未遮盖的片段（原文坐标），空片段不要。"""
    out, pos = [], 0
    for s, e, _k in merged:
        if s > pos:
            out.append((pos, s))
        pos = max(pos, e)
    if pos < n:
        out.append((pos, n))
    return out


def _settle(text: str, spans: Set[_Span], compiled: Sequence[_Compiled]) -> List[Tuple[int, int, str]]:
    """合并，再对每段未遮盖文字单独补跑规则，直到没有新命中（与 verify 的复查口径一致）。

    新命中只落在未遮盖处，每轮覆盖面严格变大，所以一定停得下来。"""
    while True:
        merged = _merge(spans)
        new: List[_Span] = []
        for a, b in _gaps(len(text), merged):
            new.extend(_rule_hits(text[a:b], a, compiled))
        if not new:
            return merged
        spans.update(new)
        _close(text, spans, new)


def _check_known(known) -> Dict[str, str]:
    """已有对照（原值 → 完整标签）：标签格式、类别段（新码或旧中文类别）要对，标签和随机尾都不重复；不对 → bad_input。"""
    if not isinstance(known, dict):
        raise _fail("bad_input") from None
    tags, hexes = set(), set()
    for raw, tag in known.items():
        if not isinstance(raw, str) or not raw or not isinstance(tag, str):
            raise _fail("bad_input") from None
        m = TAG_RE.fullmatch(tag)
        if (m is None or m.group(1) not in _SEG_KIND or tag in tags or m.group(2) in hexes
                or TAG_PREFIX in raw or MASK_MARK in raw or "\x00" in raw):
            raise _fail("bad_input") from None
        tags.add(tag)
        hexes.add(m.group(2))
    return dict(known)


def _kind_of(tag: str) -> str:
    """标签的中文类别：新码（PER…）与旧中文类别段都认。调用前都校验过格式。"""
    return _SEG_KIND[TAG_RE.fullmatch(tag).group(1)]   # type: ignore[union-attr]


def _new_tag(kind: str, used_hex: Set[str], short_names: Sequence[str]) -> str:
    """新标签（类别段用 ASCII 码）：随机尾与本会话已有的或本次已发的相同、或标签里含名单串，都重取；
    取不到 → residual / unavailable。"""
    hit_name = False
    for _ in range(_TOKEN_TRIES):
        hx = secrets.token_hex(8)
        if not isinstance(hx, str) or hx in used_hex:
            continue
        tag = "%s%s:%s>" % (TAG_PREFIX, KIND_CODES[kind], hx)
        if TAG_RE.fullmatch(tag) is None:
            continue
        if any(n in tag for n in short_names):
            hit_name = True
            continue
        used_hex.add(hx)
        return tag
    raise _fail("residual" if hit_name else "unavailable") from None


def _detect(detect: Callable[[str], Tuple[Entity, ...]], view: str) -> List[Tuple[str, str]]:
    """调一次识别器并验结构；抛异常或回来的东西不合规 → detector_failed（不带原异常）。回 [(原值, 类别)]，去重保序。"""
    got, broken = None, False
    try:
        got = detect(view)
    except Exception:                                   # noqa: BLE001  原异常文字可能含原文，一律丢掉
        broken = True
    if broken or not isinstance(got, (tuple, list)):
        raise _fail("detector_failed") from None
    seen: Dict[str, str] = {}
    for ent in got:
        if (not isinstance(ent, Entity) or not isinstance(ent.kind, str) or ent.kind not in _DETECT_KINDS
                or not isinstance(ent.value, str) or not ent.value or ent.value != ent.value.strip()
                or MASK_MARK in ent.value or TAG_PREFIX in ent.value or "\x00" in ent.value):
            raise _fail("detector_failed") from None
        if seen.setdefault(ent.value, ent.kind) != ent.kind:          # 同值异类
            raise _fail("detector_failed") from None
    return list(seen.items())


def _outside(masked: str) -> List[str]:
    """标签外的各段文字：只跳过格式完整、类别段是新码或旧中文类别的标签，两侧文字原样保留。"""
    segs, pos = [], 0
    for m in TAG_RE.finditer(masked):
        if m.group(1) not in _SEG_KIND:                 # 不是程序会生成的标签：留在段里，后面按保留前缀拒
            continue
        segs.append(masked[pos:m.start()])
        pos = m.end()
    segs.append(masked[pos:])
    return segs


# ---- 对外 ----

def prepare(text: str, *, names: FrozenSet[str], rules: Tuple[Rule, ...], known: Dict[str, str],
            detect: Callable[[str], Tuple[Entity, ...]]) -> Plan:
    """``known``：同会话已有的 原值 → 完整标签。见 PLAN 第 4 节。

    出错：输入不合第 2 节限制或 known 坏 → ``bad_input``；名单、规则不对 → ``gate_unavailable``；
    识别器出错或给的候选不合规（结构、类别、首尾空白、同值异类、在未遮盖片段里找不到）→ ``detector_failed``；
    结果复查不过（如标签撞名单）→ ``residual``。"""
    _check_text(text)
    names_t = _names(names)
    compiled = _compile(rules)
    known = _check_known(known)

    # 第一遍：名单、已知原值逐字找全（含重叠）；规则命中再逐字找全文同串
    spans: Set[_Span] = set()
    for n in names_t:
        for i in _occurrences(text, n):
            spans.add((i, i + len(n), _P_LITERAL, 0, "名单"))
    for raw, tag in known.items():
        for i in _occurrences(text, raw):
            spans.add((i, i + len(raw), _P_LITERAL, -1, _kind_of(tag)))
    first = _rule_hits(text, 0, compiled)
    spans.update(first)
    _close(text, spans, first)
    merged = _settle(text, spans, compiled)

    # 第二遍：已遮盖区间各换成一个临时标记，交识别器；候选只在未遮盖片段里逐字找全，不跨标记
    parts, pos = [], 0
    for s, e, _k in merged:
        parts.append(text[pos:s])
        parts.append(MASK_MARK)
        pos = e
    parts.append(text[pos:])
    candidates = _detect(detect, "".join(parts))
    gaps = _gaps(len(text), merged)
    for value, kind in candidates:
        found = False
        for a, b in gaps:
            for i in _occurrences(text, value, a, b):
                spans.add((i, i + len(value), _P_DETECT, 0, kind))
                found = True
        if not found:                                   # 编造、跨标记、或只在已遮盖处：整条拒绝
            raise _fail("detector_failed") from None
    merged = _settle(text, spans, compiled)

    # 标签：按最终区间的精确原串；已知原值复用原标签
    used_hex = {TAG_RE.fullmatch(t).group(2) for t in known.values()}            # type: ignore[union-attr]
    short_names = [n for n in names_t if len(n) <= _TAG_LEN]
    assigned: Dict[str, str] = {}
    used: List[Tuple[str, str]] = []
    counts: Dict[str, int] = {}
    out, pos = [], 0
    for s, e, kind in merged:
        raw = text[s:e]
        tag = assigned.get(raw)
        if tag is None:
            tag = known.get(raw) or _new_tag(kind, used_hex, short_names)
            assigned[raw] = tag
            used.append((raw, tag))
        k = _kind_of(tag)
        counts[k] = counts.get(k, 0) + 1
        out.append(text[pos:s])
        out.append(tag)
        pos = e
    out.append(text[pos:])
    masked = "".join(out)

    forbidden = set(known) | {text[s:e] for s, e, _p, _o, _k in spans} | set(assigned)
    plan = Plan(masked=masked, used=tuple(used), counts=counts, forbidden=frozenset(forbidden))
    verify(masked, names=names_t, rules=rules, forbidden=plan.forbidden)
    return plan


def verify(masked: str, *, names: FrozenSet[str], rules: Tuple[Rule, ...], forbidden: Iterable[str]) -> None:
    """最终正文复查，有残留抛 ``MaskError("residual")``。见 PLAN 第 4.3 节。

    - 整段（含标签）跑名单：命中即拒（含标签与名单相撞）。
    - 标签外的每段文字（只跳过格式完整、类别合法的标签，两侧文字不吞）：含保留前缀 ``<OB:``（坏标签、非法区间）
      或临时标记、含 ``forbidden`` 里任一原值、单独跑规则有命中，都拒。
    - 非串、空白、NUL、超过 ``PROMPT_MAX`` → ``bad_input``；名单、规则不对 → ``gate_unavailable``。"""
    if (not isinstance(masked, str) or not masked.strip() or len(masked) > PROMPT_MAX or "\x00" in masked
            or not _utf8_ok(masked)):
        raise _fail("bad_input") from None
    names_t = _names(names)
    compiled = _compile(rules)
    if isinstance(forbidden, (str, bytes)):
        raise _fail("bad_input") from None
    values = set()
    for v in forbidden:
        if not isinstance(v, str):
            raise _fail("bad_input") from None
        if v and "\x00" not in v:                       # 含 NUL 的值不可能出现在正文里
            values.add(v)

    if hits_in(masked, names_t):
        raise _fail("residual") from None
    segs = [s for s in _outside(masked) if s]
    for seg in segs:
        if TAG_PREFIX in seg or MASK_MARK in seg:
            raise _fail("residual") from None
    joined = "\x00".join(segs)                          # 段与段之间隔开，字面值跨不过去
    if any(v in joined for v in values):
        raise _fail("residual") from None
    for seg in segs:
        if _rule_hits(seg, 0, compiled):
            raise _fail("residual") from None


def restore(reply: str, allowed: Dict[str, str]) -> Tuple[str, int]:
    """``allowed``：标签 → 原值。回 (还原后的文字, 未授权的完整标签出现次数)。见 PLAN 第 5 节第 5 条。

    一次扫过、精确整串匹配：换进去的原值不再扫（不递归）；格式完整但不在 ``allowed`` 里的标签原样保留并计数，
    改坏的（格式不完整）原样保留、不计数。"""
    if not isinstance(reply, str) or not isinstance(allowed, dict):
        raise _fail("bad_input") from None
    for k, v in allowed.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise _fail("bad_input") from None
    unknown = 0

    def put(m: "re.Match[str]") -> str:
        nonlocal unknown
        raw = allowed.get(m.group(0))
        if raw is None:
            unknown += 1
            return m.group(0)
        return raw

    return TAG_RE.sub(put, reply), unknown
