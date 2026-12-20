"""脱敏发送与按轮还原（xxyi PLAN-outbox-mask.md 第 5 节）：把一段文字换成可还原占位，用户逐字看过后追加给已有会话的
Claude 一边；Claude 回复里的标签只在本机、只按截至这一轮、同会话已跑完的 Claude 轮用过的标签还原给用户看。

- :func:`review_send`：一致快照（会话建立时间、最大轮号、Claude 会话号、已有对照表；Claude 在跑就拒绝）→ 闸门先清缓存再取名单
  → :func:`~.masking.prepare` → 复查 → 用户确认（回调只收正文和各类计数，回 ``True`` 才算）→ 重查配置（``recheck``）、
  闸门再清缓存、复查、过原有的发送前检查（``Outbox._preflight``，不许「仍然发送」）→ 一个写事务里重查会话，插入这一轮
  （只存遮盖后的正文）和对照表 → 提交后另起后台进程跑（``Outbox._launch``）。
  只有取消和提交前的失败不留轮次、不留对照表；提交后起后台进程失败照样回轮号（没起进程的那一轮记出错，对照表留着，
  同值下次用回原标签），不自动重发；进程起来以后的错不标出错（交给后台进程和 ``Outbox.recover``）。
- :func:`restore_round`：只认同会话已跑完的 Claude 轮，用截至这一轮（含）同会话已跑完的 Claude 轮在 ``mask_use`` 里记的标签
  单次还原；只读，不改库。

出错一律 :class:`~.masking.MaskError`，只带固定的 ``code``（不带原文、命中、路径或底层异常，也不挂原异常）：
``bad_input``（会话号 / 轮号 / 正文不对、没有这份会话或这一轮不能看）、``gate_unavailable``（闸门查不了）、
``detector_failed``（准备时识别出错）、``residual``（复查有残留、闸门有命中）、``stale``（确认期间会话变了、配置变了、
写库冲突：重做）、``unavailable``（Claude 一边没配或在跑、没有配置文件、其余意外）。
原值和对照表只在本进程内存与本机私有库里：不打印、不写日志，不进一轮的 info / steps、代理的环境或系统提示。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Dict, Optional, Tuple

from . import masking
from .checks import PROMPT_MAX, GateHits, need_id
from .gate import GateUnavailable
from .masking import MaskError
from .store import CLAUDE, ORIGIN_TERMINAL, R_DONE

@dataclass(frozen=True)
class _Snap:
    """开始时的一致快照。``known``：同会话已有的 原值 → 完整标签（不进 repr）。"""
    created_at: float
    max_n: int
    claude_session: Optional[str]
    scope: Tuple[str, ...]
    known: Dict[str, str] = field(repr=False)


def _call(code: str, fn, *args, **kwargs):
    """调 ``fn``，出错一律换成只带固定码的 MaskError：MaskError 用它自己的码，闸门查不了是 ``gate_unavailable``，
    闸门有命中是 ``residual``，其余是 ``code``。在 except 块外面抛：新异常不挂原异常（回溯里看不到原文）。
    KeyboardInterrupt 之类照原样往上走（命令行据此回 130）。"""
    try:
        return fn(*args, **kwargs)
    except MaskError as e:
        got = e.code
    except GateUnavailable:
        got = "gate_unavailable"
    except GateHits:
        got = "residual"
    except Exception:                                            # noqa: BLE001
        got = code
    raise MaskError(got)


def _max_n(c, conv_id: str) -> int:
    return c.execute("SELECT MAX(n) FROM round WHERE conv_id=?", (conv_id,)).fetchone()[0] or 0


def _known(c, conv_id: str) -> Dict[str, str]:
    return {r["raw"]: r["token"] for r in c.execute("SELECT token, raw FROM mask_value WHERE conv_id=?", (conv_id,))}


def _snapshot(box, conv_id: str) -> _Snap:
    """一个读事务里取快照（显式 BEGIN：几条查询看到的是同一时刻），取完就放掉连接。"""
    with box.store.read() as c:
        c.execute("BEGIN")
        try:
            conv = box.store.conversation(c, conv_id)
            if conv is None:
                raise MaskError("bad_input")
            if box.store.running(c, conv_id, CLAUDE) is not None:
                raise MaskError("unavailable")
            snap = _Snap(conv["created_at"], _max_n(c, conv_id), conv["claude_session"], tuple(conv["scope"]),
                         _known(c, conv_id))
        finally:
            c.execute("ROLLBACK")
    return snap


def _names(box) -> frozenset:
    """闸门的名单：先清缓存（绕过缺省 60 秒），再现取；没配闸门、来源出错或一个串都没有都抛（不放行）。"""
    gate = box.gate
    if gate is None:
        raise MaskError("gate_unavailable")
    gate.clear()
    return frozenset(gate.strings())


def _ready(box) -> None:
    """发得出去：配了 Claude 一边、有配置文件（另起后台进程要它）、配了闸门。"""
    if box.agents.get(CLAUDE) is None or not box.config_path:
        raise MaskError("unavailable")
    if box.gate is None:
        raise MaskError("gate_unavailable")


def _check_plan(plan, snap: _Snap) -> None:
    """准备结果的形状：正文非空、不超长；``used`` 里原值、标签各不重复，标签格式完整，已有原值用回原标签，
    新原值的标签不撞已有标签。不合就不发（写库前拦住，免得事务里才撞约束）。"""
    masked = plan.masked
    if not isinstance(masked, str) or not masked.strip() or len(masked) > PROMPT_MAX:
        raise MaskError("bad_input")
    raws, tags = set(), set()
    old_tags = set(snap.known.values())
    for raw, tag in plan.used:
        if not isinstance(raw, str) or not raw or not isinstance(tag, str) or not masking.TAG_RE.fullmatch(tag):
            raise MaskError("unavailable")
        if raw in raws or tag in tags:
            raise MaskError("unavailable")
        raws.add(raw)
        tags.add(tag)
        if raw in snap.known:
            if snap.known[raw] != tag:
                raise MaskError("unavailable")
        elif tag in old_tags:
            raise MaskError("unavailable")


def _commit(box, conv_id: str, snap: _Snap, plan) -> int:
    """一个写事务（BEGIN IMMEDIATE）：会话还是快照里那份、轮号和 Claude 会话号没变、Claude 没在跑、对照表没变，
    才插入这一轮和对照表；任何一处不对或撞约束整笔回滚。"""
    with box.store.tx() as c:
        conv = box.store.conversation(c, conv_id)
        if (conv is None or conv["created_at"] != snap.created_at or _max_n(c, conv_id) != snap.max_n
                or conv["claude_session"] != snap.claude_session
                or box.store.running(c, conv_id, CLAUDE) is not None or _known(c, conv_id) != snap.known):
            raise MaskError("stale")
        n = box._insert_round(c, conv_id, CLAUDE, plan.masked, "", False, ORIGIN_TERMINAL, "", conv["claude_session"])
        if n != snap.max_n + 1:
            raise MaskError("stale")
        for raw, tag in plan.used:
            if raw not in snap.known:
                c.execute("INSERT INTO mask_value (conv_id, token, raw) VALUES (?,?,?)", (conv_id, tag, raw))
        for tag in sorted({tag for _raw, tag in plan.used}):
            c.execute("INSERT INTO mask_use (conv_id, n, token) VALUES (?,?,?)", (conv_id, n, tag))
    return n


def review_send(box, conv_id: str, text: str, *, rules, detect, confirm: Callable[[str, Dict[str, int]], bool],
                recheck: Callable[[], None]) -> Optional[int]:
    """把 ``text`` 脱敏后追加给会话 ``conv_id`` 的 Claude 一边：回新轮号（已入队，后台进程在跑），用户取消回 None。

    ``box``：:class:`~pybase.outbox.Outbox`（要配 Claude 一边、闸门、配置文件）；``rules`` / ``detect``：交给
    :func:`~.masking.prepare`；``confirm(正文, 各类计数)``：给用户看、回 ``True`` 才发（别的真值也算取消）；
    ``recheck()``：确认后重查开关与配置，变了就抛。出错见模块说明（:class:`~.masking.MaskError` 的固定码）。
    提交以后不再抛：起后台进程失败也回轮号（由 ``Outbox._spawn`` 判断要不要把这一轮记出错），调用方按轮号去看，别重发。"""
    conv_id = _call("bad_input", need_id, conv_id)
    if not isinstance(text, str):
        raise MaskError("bad_input")
    rules = _call("bad_input", tuple, rules)
    _ready(box)
    snap = _call("unavailable", _snapshot, box, conv_id)
    names = _call("gate_unavailable", _names, box)
    plan = _call("detector_failed", masking.prepare, text, names=names, rules=rules, known=dict(snap.known),
                 detect=detect)
    _call("unavailable", _check_plan, plan, snap)
    _call("residual", masking.verify, plan.masked, names=names, rules=rules, forbidden=plan.forbidden)
    if _call("unavailable", confirm, plan.masked, dict(plan.counts)) is not True:
        return None
    _call("stale", recheck)
    names = _call("gate_unavailable", _names, box)
    _call("residual", masking.verify, plan.masked, names=names, rules=rules, forbidden=plan.forbidden)
    _call("unavailable", box._preflight, CLAUDE, list(snap.scope), plan.masked, False, True)
    n = _call("stale", _commit, box, conv_id, snap, plan)
    try:                 # 已提交：轮和对照表都留着。没起进程由 _spawn 记出错；这里不抢先标（进程可能已起，会丢它的回复）
        box._launch(conv_id, n, True)
    except Exception:                                            # noqa: BLE001
        pass
    return n


def _round_and_tags(box, conv_id: str, n: int) -> Tuple[str, Dict[str, str]]:
    with box.store.read() as c:
        c.execute("BEGIN")
        try:
            r = c.execute("SELECT side, status, reply FROM round WHERE conv_id=? AND n=?", (conv_id, n)).fetchone()
            if r is None or r["side"] != CLAUDE or r["status"] != R_DONE:
                raise MaskError("bad_input")
            allowed = {t["token"]: t["raw"] for t in c.execute(       # 截至这一轮、已跑完的 Claude 轮用过的标签
                "SELECT DISTINCT v.token, v.raw FROM mask_use u "
                "JOIN round r ON r.conv_id=u.conv_id AND r.n=u.n "
                "JOIN mask_value v ON v.conv_id=u.conv_id AND v.token=u.token "
                "WHERE u.conv_id=? AND u.n<=? AND r.side=? AND r.status=?", (conv_id, n, CLAUDE, R_DONE))}
            reply = r["reply"]
        finally:
            c.execute("ROLLBACK")
    return reply, allowed


def restore_round(box, conv_id: str, n: int) -> Tuple[str, int]:
    """会话 ``conv_id`` 第 ``n`` 轮（同会话、已跑完的 Claude 轮）的回复还原版：回 (文字, 格式完整但没授权的标签次数)。
    授权的标签：同会话、第 ``n`` 轮及以前、已跑完的 Claude 轮在 ``mask_use`` 里记过的。之后的轮、出错或没跑完的轮、
    别的会话的，只在 ``mask_value`` 里没在这些轮用过的，伪造、改坏的，都原样留着；没有对照就原样回。只读，不改库。"""
    conv_id = _call("bad_input", need_id, conv_id)
    if not isinstance(n, int) or isinstance(n, bool) or n < 1:
        raise MaskError("bad_input")
    reply, allowed = _call("unavailable", _round_and_tags, box, conv_id, n)
    text, unknown = _call("unavailable", masking.restore, reply, allowed)
    return text, unknown
