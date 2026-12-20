"""pybase.outbox.review：脱敏发送与按轮还原（xxyi PLAN-outbox-mask.md 第 5 节，第 6 节 B 包的四个验收）。

只用合成的假数据：假闸门（:func:`static_source` 或测试里可变的来源）、假识别器、test_outbox 里的假 claude / omlx
可执行文件；真实的临时 SQLite 与真实另起的后台 worker 进程。不碰任何模型、网关或云端，不读任何真实资料目录。
"""
from __future__ import annotations

import json
import sqlite3
import threading

import pytest

from pybase.outbox import (CLAUDE, OMLX, ORIGIN_TERMINAL, ClaudeAgent, Gate, OmlxAgent, Outbox, outbox_from_config,
                           read_config, static_source, write_config)
from pybase.outbox.masking import TAG_RE, Entity, MaskError, Rule
from pybase.outbox.review import restore_round, review_send
from pybase.outbox.store import SCHEMA_VERSION, Store
from test_outbox import CLAUDE_PROMPT, calls, mode, rig, scope, wait_for  # noqa: F401  rig、scope 是夹具

# 合成的假值：名单里的、识别器给的、规则抓的
NAME = "星河甲"
PERSON = "虞小禾"
CODE, CODE2 = "ZX209901", "ZX209902"
RAWS = (NAME, PERSON, CODE, CODE2)
WORDS = (NAME, "无关词条")
RULES = (Rule("编号", r"ZX\d{6}"),)
TEXT = "请核对%s的报告，联系人%s，编号 %s。" % (NAME, PERSON, CODE)
FORGED = "<OB:人名:0123456789abcdef>"
BROKEN = "<OB:人名:0123>"


def fake_detect(text):
    """假的第二遍识别：只认 PERSON（收到的是第一遍遮盖过的文字）。"""
    return tuple(Entity("人名", v) for v in (PERSON,) if v in text)


class Confirm:
    """确认回调：记下收到的 (正文, 计数)，``during`` 模拟用户看稿期间别处发生的事，回 ``answer``。"""

    def __init__(self, answer=True, during=None):
        self.answer, self.during, self.seen = answer, during, []

    def __call__(self, masked, counts):
        self.seen.append((masked, dict(counts)))
        if self.during is not None:
            self.during()
        return self.answer


def mask_box(rig, sub, words=WORDS):
    """带配置文件的 Outbox（review_send 另起后台进程要它）；闸门来源是 ``words``（可传可变集合，测试里改它）。"""
    d = rig["tmp"] / sub
    cfg = rig["tmp"] / ("cfg-" + sub) / "outbox.json"
    box = Outbox(str(d), omlx=OmlxAgent([rig["omlx"]], timeout=30),
                 claude=ClaudeAgent([rig["claude"]], cwd=rig["repo"], add_dirs=[rig["other"]], timeout=30),
                 gate=Gate([static_source(words)]) if isinstance(words, tuple) else Gate([lambda: set(words)]),
                 claude_prompt=CLAUDE_PROMPT, id_prefix="conv-", config_path=str(cfg))
    write_config(cfg, data_dir=str(d), id_prefix="conv-", omlx=box.agents[OMLX], claude=box.agents[CLAUDE],
                 claude_prompt=CLAUDE_PROMPT)
    return box


def go(box, cid, text=TEXT, confirm=None, recheck=None, detect=fake_detect):
    return review_send(box, cid, text, rules=RULES, detect=detect, confirm=confirm or Confirm(),
                       recheck=recheck or (lambda: None))


def refused(code, fn, *args, **kwargs):
    with pytest.raises(MaskError) as e:
        fn(*args, **kwargs)
    err = e.value
    assert err.code == code and str(err) == code and err.__cause__ is None and err.__context__ is None, err.code
    return err


def claude_conv(box, prompt="先看看代码结构"):
    cid = box.create(CLAUDE, prompt)["id"]
    box.wait(cid, 15)
    return cid


def session(box, cid):
    with box.store.read() as c:
        return box.store.conversation(c, cid)["claude_session"]


def count(box, table, cid=None, n=None):
    sql, args = "SELECT COUNT(*) FROM %s" % table, []
    if cid is not None:
        sql, args = sql + " WHERE conv_id=?", [cid]
        if n is not None:
            sql, args = sql + " AND n=?", args + [n]
    with box.store.read() as c:
        return c.execute(sql, args).fetchone()[0]


def mapping(box, cid, n=None):
    """{原值: 完整标签}：整份会话的，或给了 n 只要这一轮用过的。"""
    with box.store.read() as c:
        if n is None:
            rows = c.execute("SELECT raw, token FROM mask_value WHERE conv_id=?", (cid,))
        else:
            rows = c.execute("SELECT v.raw, v.token FROM mask_use u JOIN mask_value v ON v.conv_id=u.conv_id AND "
                             "v.token=u.token WHERE u.conv_id=? AND u.n=?", (cid, n))
        return {r["raw"]: r["token"] for r in rows}


def sql(box, script, args=()):
    c = sqlite3.connect(box.store.path, isolation_level=None)
    try:
        c.execute("PRAGMA foreign_keys=ON")
        if args:
            c.execute(script, args)
        else:
            c.executescript(script)
    finally:
        c.close()


def raiser(exc):
    def f(*_args, **_kwargs):
        raise exc
    return f


def record_launch(box):
    """记下另起后台进程的启动（review_send 只走这条；窗口那边的 create / send 在本进程线程里跑，不记）。"""
    got, orig = [], box._launch

    def launch(cid, n, detach):
        if detach:
            got.append((cid, n, detach))
        orig(cid, n, detach)
    box._launch = launch
    return got


def done(box, cid, n, timeout=30):
    assert wait_for(lambda: box.get(cid)["rounds"][n - 1]["status"] != "running", timeout)
    return box.get(cid)["rounds"][n - 1]


def tags(text):
    return {m.group(0) for m in TAG_RE.finditer(text)}


def leaks(*things):
    blob = "".join(t if isinstance(t, str) else json.dumps(t, ensure_ascii=False) for t in things)
    return [r for r in RAWS if r in blob]


# ---------------------------------------------------------------- 存储、配置

def _tables(path):
    c = sqlite3.connect(path)
    try:
        return {r[0]: r[1] for r in c.execute("SELECT name, sql FROM sqlite_master WHERE type='table'")}
    finally:
        c.close()


def _columns(path, table):
    c = sqlite3.connect(path)
    try:
        return [r[1] for r in c.execute("PRAGMA table_info(%s)" % table)]
    finally:
        c.close()


def test_mask_v2_upgrade_permissions_and_delete(rig, tmp_path):
    # 旧配置读写不变：不给 gate_path（或给空）写出来的逐字相同、读回没有这一项；给了才写，读回原样，其余不变
    box = mask_box(rig, "v2")
    kw = dict(data_dir=str(box.data_dir), id_prefix="conv-", omlx=box.agents[OMLX], claude=box.agents[CLAUDE],
              claude_prompt=CLAUDE_PROMPT)
    old, empty, new = tmp_path / "c" / "old.json", tmp_path / "c" / "empty.json", tmp_path / "c" / "new.json"
    write_config(old, **kw)
    write_config(empty, gate_path="", **kw)
    gate_file = str(tmp_path / "闸门" / "gate.json")
    write_config(new, gate_path=gate_file, **kw)
    d_old = read_config(old)
    assert set(d_old) == {"data_dir", "id_prefix", "enabled", "omlx", "claude", "claude_prompt"}
    assert empty.read_text(encoding="utf-8") == old.read_text(encoding="utf-8")
    d_new = read_config(new)
    assert d_new["gate_path"] == gate_file and {k: v for k, v in d_new.items() if k != "gate_path"} == d_old
    assert mode(new) == 0o600 and mode(new.parent) == 0o700
    for p in (old, new):                                                      # 入口照旧不带闸门
        b = outbox_from_config(p)
        assert b.gate is None and b.config_path == str(p) and b.agents[CLAUDE].cwd == rig["repo"]

    # 一份已有的 v2 会话：Claude 跑完一轮；再拿掉两张新表（版本号仍是 2），就是升级前的旧库
    cid = claude_conv(box, "旧库里的一轮")
    s1 = session(box, cid)
    before = box.get(cid)
    db = box.store.path
    v2_cols = {t: _columns(db, t) for t in ("conversation", "round", "step")}
    sql(box, "DROP TABLE mask_use; DROP TABLE mask_value;")
    assert set(_tables(db)) == {"conversation", "round", "step"}

    b1 = mask_box(rig, "v2")                                                  # 打开旧库：补建两张表，原表原样
    first = _tables(db)
    assert set(first) == {"conversation", "round", "step", "mask_value", "mask_use"}
    assert {t: _columns(db, t) for t in v2_cols} == v2_cols
    assert _columns(db, "mask_value") == ["conv_id", "token", "raw"]
    assert _columns(db, "mask_use") == ["conv_id", "n", "token"]
    assert b1.get(cid) == before
    Store(db)                                                                 # 重复打开幂等
    Store(db)
    assert _tables(db) == first and b1.get(cid) == before
    c = sqlite3.connect(db)
    try:
        assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 2
        assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        c.close()
    assert mode(b1.data_dir) == 0o700 and mode(db) == 0o600

    item = b1.wait(b1.send(cid, CLAUDE, "旧会话接着聊")["id"], 15)           # 可续：接着上一轮的会话号
    assert [r["status"] for r in item["rounds"]] == ["done", "done"] and calls(rig, CLAUDE)[-1]["resume"] == s1

    # 两张表的约束：轮、标签要在；会话内原值、标签各自唯一
    other = claude_conv(b1, "另一份会话")
    t1, t2, t3 = ("<OB:名单:%016x>" % k for k in (1, 2, 3))
    sql(b1, "INSERT INTO mask_value (conv_id, token, raw) VALUES ('%s', '%s', '合成甲'), ('%s', '%s', '合成乙'), "
            "('%s', '%s', '合成甲');" % (cid, t1, cid, t2, other, t3))
    sql(b1, "INSERT INTO mask_use (conv_id, n, token) VALUES ('%s', 1, '%s'), ('%s', 2, '%s'), ('%s', 2, '%s'), "
            "('%s', 1, '%s');" % (cid, t1, cid, t1, cid, t2, other, t3))
    for bad, args in (("INSERT INTO mask_use (conv_id, n, token) VALUES (?, 9, ?)", (cid, t1)),       # 没有这一轮
                      ("INSERT INTO mask_use (conv_id, n, token) VALUES (?, 1, ?)", (cid, t3)),       # 别的会话的标签
                      ("INSERT INTO mask_value (conv_id, token, raw) VALUES (?, ?, '合成丙')", (cid, t1)),
                      ("INSERT INTO mask_value (conv_id, token, raw) VALUES (?, ?, '合成甲')", (cid, t3)),
                      ("INSERT INTO mask_value (conv_id, token, raw) VALUES ('conv-none', ?, '合成丁')", (t3,))):
        with pytest.raises(sqlite3.IntegrityError):
            sql(b1, bad, args)
    assert (count(b1, "mask_value"), count(b1, "mask_use")) == (3, 4)

    b1.delete(cid)                                                            # 删会话：它的两表行归零，别的会话不动
    assert (count(b1, "mask_value", cid), count(b1, "mask_use", cid)) == (0, 0)
    assert (count(b1, "mask_value"), count(b1, "mask_use")) == (1, 1)
    b1.delete(other)
    assert (count(b1, "mask_value"), count(b1, "mask_use"), count(b1, "round")) == (0, 0, 0)


# ---------------------------------------------------------------- 确认、原子性、重开

def test_mask_confirm_atomic_and_restart(rig):
    box = mask_box(rig, "atomic")
    cid = claude_conv(box)
    s1 = session(box, cid)
    launched = record_launch(box)

    # 取消：只有 True 算确认（别的真值也不算）；不留轮次、不留对照表、不启动；每次重来标签都是新抽的
    seen_tags = []
    for answer in (False, None, 1, "发送"):
        conf = Confirm(answer)
        assert go(box, cid, confirm=conf) is None
        (masked, counts), = conf.seen
        assert not leaks(masked) and len(tags(masked)) == 3
        assert all(isinstance(k, str) and isinstance(v, int) for k, v in counts.items()) and sum(counts.values()) >= 3
        seen_tags.append(tags(masked))
    assert not set.intersection(*seen_tags)
    assert len(box.get(cid)["rounds"]) == 1 and (count(box, "mask_value"), count(box, "mask_use")) == (0, 0)
    assert launched == [] and len(calls(rig, CLAUDE)) == 1

    # 模拟插表失败（写 mask_use 时库拒绝）：整笔回滚，轮次、对照表都没有，不启动；错误只有固定码
    sql(box, "CREATE TRIGGER boom BEFORE INSERT ON mask_use BEGIN SELECT RAISE(ABORT, '合成失败 %s'); END;" % NAME)
    err = refused("stale", go, box, cid)
    assert NAME not in repr(err)
    assert len(box.get(cid)["rounds"]) == 1 and (count(box, "mask_value"), count(box, "mask_use")) == (0, 0)
    assert launched == []
    sql(box, "DROP TRIGGER boom;")

    # 成功：新轮号、另起后台进程；worker 收到的就是预览稿，接着原来的 Claude 会话
    conf = Confirm()
    n = go(box, cid, confirm=conf)
    preview = conf.seen[0][0]
    assert n == 2 and launched == [(cid, 2, True)]
    r = done(box, cid, 2)
    assert r["status"] == "done" and r["side"] == CLAUDE and r["prompt"] == preview and r["source"] == "terminal"
    assert r["requester"] == "" and not r["forced"] and r["reply"] == "Claude 回复：" + preview
    c2 = calls(rig, CLAUDE)[-1]
    assert c2["prompt"] == preview and c2["resume"] == s1 and c2["system"] == CLAUDE_PROMPT
    m = mapping(box, cid)
    assert set(m) == {NAME, PERSON, CODE} and set(m.values()) == tags(preview) and mapping(box, cid, 2) == m
    cfg_text = open(box.config_path, encoding="utf-8").read()
    assert not leaks(calls(rig), box.get(cid), box.list(), cfg_text)       # argv、系统提示、环境、轮、配置都没有原值

    # 重开（另一个进程那样从配置文件建）：同值用回原标签，新值新标签；对照表只多新值那一行
    b2 = outbox_from_config(box.config_path)
    b2.gate = Gate([static_source(WORDS)])
    launched2 = record_launch(b2)
    conf = Confirm()
    n = go(b2, cid, "复核%s与%s，编号 %s。" % (NAME, PERSON, CODE2), confirm=conf)
    preview2 = conf.seen[0][0]
    assert n == 3 and launched2 == [(cid, 3, True)]
    assert m[NAME] in preview2 and m[PERSON] in preview2 and m[CODE] not in preview2 and not leaks(preview2)
    m2 = mapping(box, cid)
    assert {k: v for k, v in m2.items() if k != CODE2} == m and m2[CODE2] not in m.values()
    assert mapping(box, cid, 3) == {k: m2[k] for k in (NAME, PERSON, CODE2)}
    r = done(box, cid, 3)
    assert r["status"] == "done" and r["prompt"] == preview2
    assert calls(rig, CLAUDE)[-1]["prompt"] == preview2 and calls(rig, CLAUDE)[-1]["resume"] == session(box, cid) == s1
    assert not leaks(calls(rig), box.get(cid))


# ---------------------------------------------------------------- 竞争、闸门重载

def test_mask_race_and_gate_reload(rig):
    words = set(WORDS)
    box = mask_box(rig, "race", words)
    other = mask_box(rig, "race", words)                                      # 同一份库的另一个连接 / 进程
    cid = claude_conv(box)
    la, lb = record_launch(box), record_launch(other)

    # 两边基于同一快照都确认：只有一个写进去、只启动一次，另一个 stale
    barrier = threading.Barrier(2, timeout=20)
    got = {}

    def run(b, key):
        try:
            got[key] = go(b, cid, confirm=Confirm(during=barrier.wait))
        except MaskError as e:
            got[key] = e.code
    ts = [threading.Thread(target=run, args=(b, k)) for b, k in ((box, "a"), (other, "b"))]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    assert sorted(got.values(), key=str) == [2, "stale"], got
    assert len(la) + len(lb) == 1 and (la + lb)[0] == (cid, 2, True)
    assert done(box, cid, 2)["status"] == "done" and len(calls(rig, CLAUDE)) == 2
    assert count(box, "mask_use", cid, 2) == count(box, "mask_value", cid) == 3
    base_rows = count(box, "mask_value")

    def nothing_sent(conv_id, rounds):
        assert len(box.get(conv_id)["rounds"]) == rounds and count(box, "mask_value") == base_rows
        assert la == [] and lb == [] and len(calls(rig, CLAUDE)) == claude_calls

    la.clear()
    lb.clear()
    claude_calls = len(calls(rig, CLAUDE))

    # 确认期间会话被删
    gone = claude_conv(box, "要被删掉的会话")
    claude_calls += 1
    refused("stale", go, box, gone, confirm=Confirm(during=lambda: other.delete(gone)))
    assert count(box, "mask_value", gone) == 0 and la == []

    # 确认期间插进来一轮（窗口那边发了一条）
    def butt_in():
        other.wait(other.send(cid, CLAUDE, "窗口那边插进来一轮")["id"], 15)
    refused("stale", go, box, cid, confirm=Confirm(during=butt_in))
    claude_calls += 1
    nothing_sent(cid, 3)

    # 开始时 Claude 一边在跑：直接拒绝，不调识别器、不给用户看
    other.send(cid, CLAUDE, "慢慢来")
    assert wait_for(lambda: len(calls(rig, CLAUDE)) == claude_calls + 1)
    asked, conf = [], Confirm()
    refused("unavailable", go, box, cid, confirm=conf, detect=lambda t: asked.append(t) or ())
    assert asked == [] and conf.seen == []
    other.stop(cid, CLAUDE)
    claude_calls += 1
    nothing_sent(cid, 4)

    # 确认期间名单里多了正文里还露着的词：闸门先清缓存再取，复查拦下
    box.gate.strings()                                                        # 缓存是热的（ttl 60 秒）
    refused("residual", go, box, cid, confirm=Confirm(during=lambda: words.add("核对")))
    nothing_sent(cid, 4)
    words.discard("核对")

    # 确认期间来源失效 / 取不到串；开始时就失效（缓存热着也不放过）、没配闸门：一律不发
    boom = raiser(OSError("合成的来源错误 %s" % NAME))
    good = lambda: set(words)                                                 # noqa: E731
    flaky = {"src": good}
    box.gate = Gate([lambda: flaky["src"]()])
    for bad in (boom, set):
        flaky["src"] = good
        err = refused("gate_unavailable", go, box, cid, confirm=Confirm(during=lambda b=bad: flaky.update(src=b)))
        assert NAME not in repr(err)
        nothing_sent(cid, 4)
    flaky["src"] = good
    box.gate.strings()                                                        # 缓存热着、里面是好的名单
    flaky["src"] = boom
    asked = []
    refused("gate_unavailable", go, box, cid, detect=lambda t: asked.append(t) or ())
    box.gate = None
    refused("gate_unavailable", go, box, cid, detect=lambda t: asked.append(t) or ())
    assert asked == []
    nothing_sent(cid, 4)

    # 确认后重查配置不过：照它的码；别的异常收成 stale，不带原文
    box.gate = Gate([static_source(WORDS)])
    refused("stale", go, box, cid, recheck=raiser(MaskError("stale")))
    refused("unavailable", go, box, cid, recheck=raiser(MaskError("unavailable")))
    err = refused("stale", go, box, cid, recheck=raiser(RuntimeError("配置变了 %s" % NAME)))
    assert NAME not in repr(err)
    nothing_sent(cid, 4)


# ---------------------------------------------------------------- 按轮还原的隔离

def test_mask_restore_round_isolation(rig, scope):
    box = mask_box(rig, "restore")
    cid = box.create(OMLX, "先在本地看看", scope=scope, origin=ORIGIN_TERMINAL, requester="测试方")["id"]
    box.wait(cid, 15)                                                         # 第 1 轮：omlx
    box.forward(cid, "转回给发起方的话")                                       # 第 2 轮：转回（发起方还没取）
    assert go(box, cid, "第一段：%s 的编号 %s" % (NAME, CODE)) == 3
    assert done(box, cid, 3)["status"] == "done"
    assert go(box, cid, "第二段：联系人 %s" % PERSON) == 4
    assert done(box, cid, 4)["status"] == "done"
    oid = claude_conv(box, "另一份会话")
    assert go(box, oid, "别的会话：%s" % NAME) == 2
    assert done(box, oid, 2)["status"] == "done"

    m3, m4, mo = mapping(box, cid, 3), mapping(box, cid, 4), mapping(box, oid, 2)
    assert set(m3) == {NAME, CODE} and set(m4) == {PERSON} and set(mo) == {NAME}
    assert mo[NAME] != m3[NAME]                                               # 每份会话各自抽标签

    # 第 3 轮的回复里还带着：同会话别的轮的标签、别的会话的标签、伪造的、改坏的
    reply3 = "回复：%s / %s / %s / %s / %s / %s" % (m3[NAME], m3[CODE], m4[PERSON], mo[NAME], FORGED, BROKEN)
    sql(box, "UPDATE round SET reply=? WHERE conv_id='%s' AND n=3" % cid, (reply3,))
    reply_o = "别的会话回复：%s / %s" % (mo[NAME], m3[NAME])
    sql(box, "UPDATE round SET reply=? WHERE conv_id='%s' AND n=2" % oid, (reply_o,))

    # 没跑完的、出错的 Claude 轮不给看
    for status in ("running", "failed"):
        sql(box, "UPDATE round SET status='%s' WHERE conv_id='%s' AND n=3" % (status, cid))
        refused("bad_input", restore_round, box, cid, 3)
    sql(box, "UPDATE round SET status='done' WHERE conv_id='%s' AND n=3" % cid)

    before = (box.get(cid), box.get(oid), box.list(), box.list(q=NAME), box.list(origin="terminal"),
              count(box, "mask_value"), count(box, "mask_use"), session(box, cid), session(box, oid))
    assert before[3] == []                                                    # 原值搜不到

    assert restore_round(box, cid, 3) == ("回复：%s / %s / %s / %s / %s / %s" % (
        NAME, CODE, m4[PERSON], mo[NAME], FORGED, BROKEN), 3)                 # 只还原本轮的；未知只数格式完整的
    assert restore_round(box, cid, 4) == ("Claude 回复：第二段：联系人 " + PERSON, 0)
    assert restore_round(box, oid, 2) == ("别的会话回复：%s / %s" % (NAME, m3[NAME]), 1)
    assert restore_round(box, oid, 1) == (box.get(oid)["rounds"][0]["reply"], 0)  # 没有对照：原样

    for args in ((cid, 1), (cid, 2), (cid, 5), (cid, 0), (cid, -1), (cid, True), (cid, "3"), (cid, 3.0),
                 (oid, 3), ("conv-none", 1), ("conv-没有", 1), (None, 1)):
        refused("bad_input", restore_round, box, *args)                       # omlx 轮、转回、没有的轮、号不对

    after = (box.get(cid), box.get(oid), box.list(), box.list(q=NAME), box.list(origin="terminal"),
             count(box, "mask_value"), count(box, "mask_use"), session(box, cid), session(box, oid))
    assert after == before                                         # 看过不改库：rev、搜索、列表、接着聊的会话号都一样
    assert box.take_reply(cid) == "转回给发起方的话" and box.take_reply(cid) is None   # 发起方队列没被动过
    assert not leaks(box.get(cid), box.get(oid), box.list())
