"""pybase.wechat 核心库测试。

测试里自带一个独立的 SQLCipher 4 加密器（PBKDF2 用 hashlib，AES 用 cryptography），
把普通 SQLite 加密成「微信式」测试库（含 WAL）。另有一条用真 SQLCipher 命令行生成库的交叉验证
（conda 装了 sqlcipher 才跑）。
"""
import hashlib
import importlib
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import threading
import time

import pytest

pytest.importorskip("cryptography")

from pybase import wechat  # noqa: E402
from pybase.wechat import archive as arc  # noqa: E402
from pybase.wechat import mirror as mir  # noqa: E402
from pybase.wechat import query as q  # noqa: E402
from pybase.wechat import sqlcipher as sc  # noqa: E402

PS = 4096
KEY = bytes(range(1, 33))        # 32 字节二进制口令
ME = "wxid_me"
ACCOUNT = "wxid_me_ab12"


# ------------------------------------------------------------------ 测试用加密器

def _keys(pw, salt):
    enc = hashlib.pbkdf2_hmac("sha512", pw, salt, 256000, 32)
    mac = hashlib.pbkdf2_hmac("sha512", enc, bytes(b ^ 0x3A for b in salt), 2, 32)
    return enc, mac


_KC = {}


def keys(pw, salt):
    if (pw, salt) not in _KC:
        _KC[(pw, salt)] = _keys(pw, salt)
    return _KC[(pw, salt)]


def enc_page(pw, salt, plain, pgno):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    import hmac
    enc, mac = keys(pw, salt)
    off = 16 if pgno == 1 else 0
    iv = os.urandom(16)
    e = Cipher(algorithms.AES(enc), modes.CBC(iv)).encryptor()
    ct = e.update(plain[off:PS - 80]) + e.finalize()
    body = (salt if pgno == 1 else b"") + ct + iv
    tag = hmac.new(mac, body[off:] + struct.pack("<I", pgno), hashlib.sha512).digest()
    return body + tag


def enc_db(pw, salt, plain_bytes):
    assert len(plain_bytes) % PS == 0
    return b"".join(enc_page(pw, salt, plain_bytes[i:i + PS], i // PS + 1)
                    for i in range(0, len(plain_bytes), PS))


def _ck(data, s0, s1):
    w = struct.unpack("<%dI" % (len(data) // 4), data)      # 测试 WAL 用小端校验和（魔数 ...82）
    for a, b in zip(w[0::2], w[1::2]):
        s0 = (s0 + a + s1) & 0xFFFFFFFF
        s1 = (s1 + b + s0) & 0xFFFFFFFF
    return s0, s1


def enc_wal(pw, salt, plain_wal, uncommitted_tail=False):
    """普通 WAL → 加密 WAL：帧体加密，校验和链在密文上重算。"""
    head = plain_wal[:32]
    magic, ver, wps, seq, s1_, s2_, c1, c2 = struct.unpack(">8I", head)
    assert magic == 0x377F0682 and wps == PS
    out, c = [head], (c1, c2)
    n = (len(plain_wal) - 32) // (24 + PS)
    last_commit = None
    for i in range(n):
        pos = 32 + i * (24 + PS)
        pgno, dbsize = struct.unpack(">2I", plain_wal[pos:pos + 8])
        if dbsize:
            last_commit = i
    for i in range(n):
        pos = 32 + i * (24 + PS)
        pgno, dbsize, a, b = struct.unpack(">4I", plain_wal[pos:pos + 16])
        if uncommitted_tail and i == last_commit:
            dbsize = 0
        body = enc_page(pw, salt, plain_wal[pos + 24:pos + 24 + PS], pgno)
        fh = struct.pack(">4I", pgno, dbsize, a, b)
        c = _ck(fh[:8], *c)
        c = _ck(body, *c)
        out += [fh + struct.pack(">2I", *c), body]
    return b"".join(out)


def init_plain(path):
    """建一个 reserve=80 的空 SQLite（头偏移 20 = 80，页内容区起点 4016），再切 WAL 模式。"""
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(path + ext):
            os.unlink(path + ext)
    c = sqlite3.connect(path)
    c.execute("pragma page_size=4096")
    c.execute("pragma user_version=1")
    c.commit()
    c.close()
    b = bytearray(open(path, "rb").read())
    b[20] = 80
    b[105:107] = (PS - 80).to_bytes(2, "big")
    open(path, "wb").write(b)
    c = sqlite3.connect(path)
    c.execute("pragma journal_mode=wal")
    c.execute("pragma wal_autocheckpoint=0")
    return c


class Src:
    """一个测试库：普通库在 WAL 模式，checkpoint 后的主文件加密一次固定下来，
    之后的修改只出现在（加密的）-wal 里，模拟微信运行中的状态。"""

    def __init__(self, tmp, name, salt, schema_fn=None, pw=KEY):
        self.pw, self.salt = pw, salt
        self.plain = str(tmp / (name + ".plain"))
        self.conn = init_plain(self.plain)
        if schema_fn:
            schema_fn(self.conn)
            self.conn.commit()
        self.conn.execute("pragma wal_checkpoint(truncate)")
        self.enc_main = enc_db(pw, salt, open(self.plain, "rb").read())

    def publish(self, dest, uncommitted_tail=False, with_wal=True):
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(self.enc_main)
        wal = self.plain + "-wal"
        if os.path.exists(dest + "-wal"):
            os.unlink(dest + "-wal")
        if with_wal and os.path.exists(wal) and os.path.getsize(wal) > 32:
            with open(dest + "-wal", "wb") as f:
                f.write(enc_wal(self.pw, self.salt, open(wal, "rb").read(), uncommitted_tail))


def mdb(chat):
    return "Msg_" + hashlib.md5(chat.encode()).hexdigest()


MSG_DDL = """CREATE TABLE {t}(local_id INTEGER PRIMARY KEY AUTOINCREMENT, server_id INTEGER,
 local_type INTEGER, sort_seq INTEGER, real_sender_id INTEGER, create_time INTEGER, status INTEGER,
 message_content TEXT, WCDB_CT_message_content INTEGER)"""
T0 = 1_700_000_000

ZSTD_OK = importlib.util.find_spec("zstandard") is not None


def zc(s: str) -> bytes:
    import zstandard
    return zstandard.ZstdCompressor().compress(s.encode())


def add_msg(c, chat, lid, ltype, sender_rowid, ts, content, ct=0):
    c.execute(f"INSERT INTO {mdb(chat)}(local_id,server_id,local_type,sort_seq,real_sender_id,create_time,"
              "status,message_content,WCDB_CT_message_content) VALUES(?,?,?,?,?,?,?,?,?)",
              (lid, 9000 + lid, ltype, lid, sender_rowid, ts, 2, content, ct))


def contact_schema(c):
    c.execute("CREATE TABLE contact(id INTEGER PRIMARY KEY, username TEXT, local_type INTEGER, alias TEXT,"
              " remark TEXT, nick_name TEXT)")
    c.executemany("INSERT INTO contact VALUES(?,?,?,?,?,?)", [
        (1, ME, 1, "", "", "我"), (2, "wxid_alice", 1, "ali", "爱丽丝", "Alice"),
        (3, "wxid_bob", 1, "", "", "Bob"), (4, "123@chatroom", 2, "", "", "测试群"),
        (5, "wxid_carol", 1, "", "", "Alice 的姐姐")])
    c.execute("CREATE TABLE chat_room(id INTEGER PRIMARY KEY, username TEXT, owner TEXT)")
    c.execute("INSERT INTO chat_room VALUES(1,'123@chatroom','wxid_bob')")
    c.execute("CREATE TABLE chatroom_member(room_id INTEGER, member_id INTEGER)")
    c.executemany("INSERT INTO chatroom_member VALUES(1,?)", [(1,), (3,)])


def session_schema(c):
    c.execute("CREATE TABLE SessionTable(username TEXT PRIMARY KEY, type INTEGER, unread_count INTEGER,"
              " summary TEXT, draft TEXT, status INTEGER, last_timestamp INTEGER, sort_timestamp INTEGER,"
              " last_msg_locald_id INTEGER, last_msg_type INTEGER, last_msg_sender TEXT)")
    c.executemany("INSERT INTO SessionTable VALUES(?,?,?,?,?,?,?,?,?,?,?)", [
        ("wxid_alice", 1, 0, "hi", "", 0, T0 + 50, T0 + 50, 5, 1, "wxid_alice"),
        ("wxid_bob", 1, 2, "yo", "", 0, T0 + 20, T0 + 20, 1, 1, "wxid_bob"),
        ("123@chatroom", 2, 0, "大家好", "", 0, T0 + 40, T0 + 40, 2, 1, "wxid_bob")])


def message_schema(zstd=True):
    def f(c):
        c.execute("CREATE TABLE name2id(username TEXT PRIMARY KEY, is_session INTEGER)")   # 真机(4.2.0)形态：小写表名、列 username
        c.executemany("INSERT INTO name2id VALUES(?,?)",
                      [(ME, 0), ("wxid_alice", 1), ("wxid_bob", 1), ("123@chatroom", 1)])
        for chat in ("wxid_alice", "wxid_bob", "123@chatroom"):
            c.execute(MSG_DDL.format(t=mdb(chat)))
        long = "很长的一段话" * 50
        add_msg(c, "wxid_alice", 1, 1, 2, T0 + 1, "你好")
        add_msg(c, "wxid_alice", 2, 1, 1, T0 + 2, "hello world")
        add_msg(c, "wxid_alice", 3, 49, 2, T0 + 3,
                "<msg><appmsg><title>报告.pdf</title><type>6</type></appmsg></msg>")
        add_msg(c, "wxid_alice", 4, 43, 2, T0 + 4, '<msg><videomsg md5="abcd1234abcd1234" length="9"/></msg>')
        if zstd and ZSTD_OK:
            add_msg(c, "wxid_alice", 5, 1, 2, T0 + 5, zc(long), 4)
        else:
            add_msg(c, "wxid_alice", 5, 1, 2, T0 + 5, long)
        add_msg(c, "wxid_bob", 1, 1, 3, T0 + 20, "yo")
        add_msg(c, "123@chatroom", 1, 10000, 0, T0 + 30, "你被邀请入群")
        add_msg(c, "123@chatroom", 2, 1, 3, T0 + 40, "wxid_bob:\n大家好")
        add_msg(c, "123@chatroom", 3, 1, 1, T0 + 41, "wxid_me:\n我来了")
    return f


def media_schema(c):
    c.execute("CREATE TABLE VoiceInfo(local_id INTEGER, svr_id INTEGER, voice_data BLOB)")
    c.executemany("INSERT INTO VoiceInfo VALUES(?,?,?)", [(11, 7001, b"\x02#!SILK\x00\x01"), (12, 7002, b"\xff\xfe")])


class World:
    """一个假账号目录 + 各库的 Src。"""

    def __init__(self, tmp, zstd=True):
        self.tmp = tmp
        self.acc = tmp / ACCOUNT
        self.dbs = self.acc / "db_storage"
        self.work = tmp / "work"
        self.src = {
            "contact/contact.db": Src(tmp, "contact", b"C" * 16, contact_schema),
            "session/session.db": Src(tmp, "session", b"S" * 16, session_schema),
            "message/message_0.db": Src(tmp, "message", b"M" * 16, message_schema(zstd)),
            "message/media_0.db": Src(tmp, "media", b"D" * 16, media_schema),
        }
        self.publish()

    def publish(self, **kw):
        for rel, s in self.src.items():
            s.publish(str(self.dbs / rel), **kw)

    def sync(self, **kw):
        return wechat.sync(self.acc, KEY, self.work, **kw)

    @property
    def archive(self):
        return str(self.work / "archive.sqlite")


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def rows(path, sql, *a):
    c = sqlite3.connect(path)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


# ------------------------------------------------------------------ sqlcipher

def test_verify_key_right_and_wrong(world):
    p = str(world.dbs / "session/session.db")
    assert sc.verify_key(p, KEY) is True
    assert sc.verify_key(p, bytes(32)) is False
    assert sc.verify_key(p, KEY[:-1]) is False
    assert sc.verify_key(str(world.dbs / "nope.db"), KEY) is False
    short = world.tmp / "short.db"
    short.write_bytes(b"x" * 100)
    assert sc.verify_key(str(short), KEY) is False
    zero = world.tmp / "zero.db"
    zero.write_bytes(bytes(PS))
    assert sc.verify_key(str(zero), KEY) is False
    with pytest.raises(TypeError):
        sc.verify_key(p, "str")


def test_kdf_cached_and_page_roundtrip():
    sc.derive_keys.cache_clear()
    salt = b"\x01" * 16
    a = sc.derive_keys(KEY, salt)
    assert a == keys(KEY, salt)                 # 与测试里独立（hashlib）实现一致
    sc.derive_keys(KEY, salt)
    assert sc.derive_keys.cache_info().hits >= 1
    plain = bytes(range(256)) * 16
    plain = plain[:PS - 80] + bytes(80)
    ct = enc_page(KEY, salt, plain, 7)
    assert sc.decrypt_page(KEY, salt, ct, 7) == plain
    with pytest.raises(sc.SqlcipherError):
        sc.decrypt_page(KEY, salt, ct, 8)       # 页号进 HMAC
    bad = bytearray(ct)
    bad[100] ^= 1
    with pytest.raises(sc.SqlcipherError):
        sc.decrypt_page(KEY, salt, bytes(bad), 7)


def test_decrypt_db_with_wal(tmp_path):
    s = Src(tmp_path, "m", b"X" * 16, message_schema(False))
    add_msg(s.conn, "wxid_bob", 2, 1, 3, T0 + 60, "wal里的新消息")
    s.conn.commit()
    dst = str(tmp_path / "enc" / "m.db")
    s.publish(dst)
    out = str(tmp_path / "plain.db")
    info = sc.decrypt_db(dst, KEY, out)
    assert info["wal_frames"] > 0
    assert rows(out, "pragma integrity_check") == [("ok",)]
    assert rows(out, f"select count(*) from {mdb('wxid_bob')}") == [(2,)]
    with pytest.raises(sc.BadKeyError):
        sc.decrypt_db(dst, bytes(32), str(tmp_path / "bad.db"))


def test_wal_only_committed_frames(tmp_path):
    s = Src(tmp_path, "m", b"X" * 16, message_schema(False))
    add_msg(s.conn, "wxid_bob", 2, 1, 3, T0 + 60, "第二条")
    s.conn.commit()
    dst = str(tmp_path / "enc" / "m.db")
    s.publish(dst, uncommitted_tail=True)       # 最后一个提交帧被改成非提交 → 整批不算
    out = str(tmp_path / "plain.db")
    sc.decrypt_db(dst, KEY, out)
    assert rows(out, f"select count(*) from {mdb('wxid_bob')}") == [(1,)]
    # WAL 截断一半帧：只认完整且连续的
    w = open(dst + "-wal", "rb").read()
    open(dst + "-wal", "wb").write(w[:32 + (24 + PS) // 2])
    sc.decrypt_db(dst, KEY, out)
    assert rows(out, f"select count(*) from {mdb('wxid_bob')}") == [(1,)]


def test_wal_checksum_break_stops_replay(tmp_path):
    s = Src(tmp_path, "m", b"X" * 16, message_schema(False))
    add_msg(s.conn, "wxid_bob", 2, 1, 3, T0 + 60, "第二条")
    s.conn.commit()
    dst = str(tmp_path / "enc" / "m.db")
    s.publish(dst)
    w = bytearray(open(dst + "-wal", "rb").read())
    w[32 + 24 + 500] ^= 0xFF                    # 第一帧密文翻一位
    open(dst + "-wal", "wb").write(w)
    img = sc.EncryptedImage(dst, dst + "-wal")
    assert img.wal_frames == 0


# ------------------------------------------------------------------ 与真 SQLCipher 交叉验证

def test_cross_check_real_sqlcipher(tmp_path):
    """真 SQLCipher 4（pip 的 sqlcipher3 绑定，自带 amalgamation）生成库 → 我们的解密器解开。
    口令用 32 个可打印 ASCII 字节：文本口令与 sqlite3_key(32 字节) 同样经 KDF，字节一致。"""
    sqlcipher3 = pytest.importorskip("sqlcipher3")
    pw = b"0123456789abcdefghijklmnopqrstuv"
    db = str(tmp_path / "real.db")

    def setup(c):
        c.execute(f"PRAGMA key='{pw.decode()}'")
        # 对齐 SQLCipher 4 默认
        c.execute("PRAGMA cipher_page_size=4096")
        c.execute("PRAGMA kdf_iter=256000")
        c.execute("PRAGMA cipher_hmac_algorithm=HMAC_SHA512")
        c.execute("PRAGMA cipher_kdf_algorithm=PBKDF2_HMAC_SHA512")

    c = sqlcipher3.connect(db)
    setup(c)
    c.execute("create table t(i integer primary key, s text)")
    c.executemany("insert into t(s) values(?)", ((os.urandom(150).hex(),) for _ in range(300)))
    c.commit()
    c.execute("PRAGMA journal_mode=wal")
    c.execute("PRAGMA wal_autocheckpoint=0")
    c.execute("insert into t(s) select s from t")           # 600 行，新页只在 WAL 里
    c.commit()
    snap = tmp_path / "snap"
    snap.mkdir()
    shutil.copy(db, snap / "real.db")                        # 连接还开着：拷到的就是微信运行中的状态
    shutil.copy(db + "-wal", snap / "real.db-wal")
    c.close()
    sdb = str(snap / "real.db")
    assert os.path.getsize(sdb + "-wal") > 32
    assert sc.verify_key(sdb, pw) is True
    assert sc.verify_key(sdb, bytes(32)) is False
    out = str(tmp_path / "plain.db")
    info = sc.decrypt_db(sdb, pw, out)
    assert info["wal_frames"] > 0
    assert rows(out, "pragma integrity_check") == [("ok",)]
    assert rows(out, "select count(*) from t") == [(600,)]
    # 镜像路径也走一遍
    r = mir.mirror_db(sdb, str(tmp_path / "mirror"), pw)
    assert r["status"] == "ok" and rows(r["path"], "select count(*) from t") == [(600,)]


# ------------------------------------------------------------------ mirror

def test_mirror_incremental_pages(tmp_path):
    s = Src(tmp_path, "m", b"X" * 16, message_schema(False))
    src = str(tmp_path / "wx" / "message_0.db")
    s.publish(src)
    md = str(tmp_path / "mirror")
    r1 = mir.mirror_db(src, md, KEY)
    assert r1["status"] == "ok" and r1["changed"] and r1["pages_changed"] == r1["pages"]
    r2 = mir.mirror_db(src, md, KEY)             # 源没动：直接返回
    assert r2["status"] == "ok" and not r2["changed"]
    add_msg(s.conn, "wxid_bob", 2, 1, 3, T0 + 60, "新")
    s.conn.commit()
    s.publish(src)
    r3 = mir.mirror_db(src, md, KEY)
    assert r3["changed"] and 0 < r3["pages_changed"] < r3["pages"] + 1
    assert r3["pages_changed"] <= 3 and r3["gen"] == r1["gen"] + 1
    assert rows(r3["path"], f"select count(*) from {mdb('wxid_bob')}") == [(2,)]
    # 镜像文件是普通 SQLite，权限 600
    assert open(r3["path"], "rb").read(16) == b"SQLite format 3\x00"
    assert (os.stat(r3["path"]).st_mode & 0o777) == 0o600


def test_mirror_bad_key_and_salt_changed(tmp_path):
    s = Src(tmp_path, "m", b"X" * 16, message_schema(False))
    src = str(tmp_path / "wx" / "message_0.db")
    s.publish(src)
    md = str(tmp_path / "mirror")
    assert mir.mirror_db(src, md, bytes(32))["status"] == "bad_key"
    assert not os.path.exists(os.path.join(md, "message_0.db"))
    r = mir.mirror_db(src, md, KEY)
    before = open(r["path"], "rb").read()
    s2 = Src(tmp_path, "m2", b"Y" * 16, message_schema(False))     # 换 salt 重加密
    s2.publish(src)
    r2 = mir.mirror_db(src, md, KEY)
    assert r2["status"] == "salt_changed"
    assert open(r["path"], "rb").read() == before                  # 原镜像丝毫未动
    r3 = mir.mirror_db(src, md, KEY, accept_new_salt=True)         # 确认后：旧镜像改名保留
    assert r3["status"] == "ok"
    kept = [f for f in os.listdir(md) if ".salt-" in f and not f.endswith((".json", ".pages"))]
    assert len(kept) == 1 and open(os.path.join(md, kept[0]), "rb").read() == before


def test_mirror_incomplete_state_rewrites(tmp_path):
    s = Src(tmp_path, "m", b"X" * 16, message_schema(False))
    src = str(tmp_path / "wx" / "message_0.db")
    s.publish(src)
    md = str(tmp_path / "mirror")
    r = mir.mirror_db(src, md, KEY)
    # 模拟崩溃：状态标未完成、镜像内容被写坏
    import json
    st = json.load(open(r["path"] + ".mirror.json"))
    st["complete"] = False
    json.dump(st, open(r["path"] + ".mirror.json", "w"))
    with open(r["path"], "r+b") as f:
        f.seek(PS * 2)
        f.write(b"\xAA" * 64)
    r2 = mir.mirror_db(src, md, KEY)
    assert r2["pages_changed"] == r2["pages"]
    assert rows(r2["path"], "pragma integrity_check") == [("ok",)]


def test_mirror_never_writes_source(world):
    def tree():
        out = {}
        for root, _, fs in os.walk(world.dbs):
            for f in fs:
                p = os.path.join(root, f)
                out[p] = (os.path.getsize(p), os.stat(p).st_mtime_ns, hashlib.md5(open(p, "rb").read()).hexdigest())
        return out
    before = tree()
    world.sync()
    assert tree() == before


# ------------------------------------------------------------------ sync / archive

def test_sync_full(world):
    seen = []
    r = world.sync(progress=lambda *a: seen.append(a))
    assert r["ok"], r["errors"]
    assert r["new_messages"] == 3 + 5 + 1 + 0 + 0 or r["new_messages"] == 5 + 1 + 3
    assert {p for p, _, _ in seen} == {"mirror", "archive"}
    assert set(r["dbs"]) == {"contact/contact.db", "session/session.db", "message/message_0.db",
                             "message/media_0.db"}
    a = world.archive
    # 联系人显示名优先级 remark → nick_name → alias → username
    names = dict(rows(a, "select username, display_name from contacts"))
    assert names["wxid_alice"] == "爱丽丝" and names["wxid_bob"] == "Bob"
    # 群成员
    assert sorted(rows(a, "select member from group_members where room='123@chatroom'")) == sorted([(ME,), ("wxid_bob",)])
    # 单聊
    m = {x[0]: x for x in rows(a, "select local_id, sender, is_self, text, media_kind, media_name, media_path,"
                                   " base_type from messages where chat='wxid_alice'")}
    assert m[1][1:4] == ("wxid_alice", 0, "你好")
    assert m[2][1:3] == (ME, 1)
    assert m[3][3] == "报告.pdf" and m[3][4:6] == ("file", "报告.pdf")
    assert m[3][6].startswith("msg/file/") and m[3][6].endswith("/报告.pdf")
    assert m[4][4:6] == ("video", "abcd1234abcd1234.mp4") and m[4][6].endswith("/abcd1234abcd1234.mp4")
    assert m[5][3] == "很长的一段话" * 50
    # 群消息：前缀剥掉，发送者来自前缀
    g = {x[0]: x for x in rows(a, "select local_id, sender, is_self, text, raw from messages "
                                   "where chat='123@chatroom'")}
    assert g[2][1:4] == ("wxid_bob", 0, "大家好") and g[2][4] == "wxid_bob:\n大家好".encode()
    assert g[3][1:4] == (ME, 1, "我来了")
    assert g[1][3] == "你被邀请入群"
    # 会话表
    assert rows(a, "select unread_count, kind from chats where username='wxid_bob'") == [(2, "person")]
    assert rows(a, "select kind from chats where username='123@chatroom'") == [("group",)]
    # media 库：原样搬整表
    assert rows(a, "select _rowid, local_id, svr_id, voice_data from raw_media_0__VoiceInfo order by 1") == [
        (1, 11, 7001, b"\x02#!SILK\x00\x01"), (2, 12, 7002, b"\xff\xfe")]


@pytest.mark.skipif(not ZSTD_OK, reason="没装 zstandard，没法造 zstd 正文")
def test_zstd_body_decompressed_and_raw_kept(world):
    world.sync()
    ct, raw, text = rows(world.archive, "select ct, raw, text from messages where chat='wxid_alice' "
                                         "and local_id=5")[0]
    assert ct == 4 and raw.decode() == text == "很长的一段话" * 50


@pytest.mark.skipif(not ZSTD_OK, reason="没装 zstandard")
def test_zstd_unavailable_clear_error_and_retry(world, monkeypatch):
    monkeypatch.setattr(arc, "_BACKENDS", ())
    monkeypatch.setattr(arc, "_decompressor", None)
    r = world.sync()
    assert not r["ok"]
    assert any("zstd" in e for e in r["errors"])
    assert r["dbs"]["message/message_0.db"]["archived"] == "error"
    assert rows(world.archive, "select count(*) from messages") == [(0,)]       # 整库回滚
    monkeypatch.undo()
    monkeypatch.setattr(arc, "_decompressor", None)
    r2 = world.sync()                                                             # 修好后自动补上
    assert r2["ok"] and r2["new_messages"] == 9


def test_incremental_append_and_deletion_kept(world):
    world.sync()
    ms = world.src["message/message_0.db"]
    add_msg(ms.conn, "wxid_bob", 2, 1, 3, T0 + 100, "第二条")
    add_msg(ms.conn, "123@chatroom", 4, 1, 3, T0 + 101, "wxid_bob:\n新群消息")
    ms.conn.execute(f"DELETE FROM {mdb('wxid_alice')} WHERE local_id IN (1,2)")     # 微信里删掉
    ms.conn.commit()
    world.publish()
    r = world.sync()
    assert r["ok"] and r["new_messages"] == 2
    a = world.archive
    assert rows(a, "select count(*) from messages where chat='wxid_alice'") == [(5,)]   # 删了的还在
    assert rows(a, "select text from messages where chat='wxid_alice' and local_id=1") == [("你好",)]
    assert rows(a, "select sender, text from messages where chat='123@chatroom' and local_id=4") == [
        ("wxid_bob", "新群消息")]
    # 没变化再跑一轮：不重复
    r = world.sync()
    assert r["new_messages"] == 0
    assert rows(a, "select count(*) from messages") == [(11,)]
    # 水位存在归档里
    assert rows(a, "select last_id from watermark where tbl=?", mdb("wxid_alice")) == [(5,)]


def test_archive_append_only_triggers(world):
    world.sync()
    c = sqlite3.connect(world.archive)
    with pytest.raises(sqlite3.DatabaseError):
        c.execute("UPDATE messages SET text='x'")
    with pytest.raises(sqlite3.DatabaseError):
        c.execute("DELETE FROM messages")
    c.close()


def test_contacts_latest_wins_and_never_deleted(world):
    world.sync()
    cs = world.src["contact/contact.db"]
    cs.conn.execute("UPDATE contact SET remark='小爱' WHERE username='wxid_alice'")
    cs.conn.execute("DELETE FROM contact WHERE username='wxid_carol'")
    cs.conn.commit()
    world.publish()
    world.sync()
    names = dict(rows(world.archive, "select username, display_name from contacts"))
    assert names["wxid_alice"] == "小爱"
    assert "wxid_carol" in names


def test_salt_changed_keeps_mirror_and_archive(world, tmp_path):
    world.sync()
    a_before = rows(world.archive, "select count(*), sum(length(raw)) from messages")
    mpath = world.work / "mirror" / "message/message_0.db"
    m_before = mpath.read_bytes()
    # 微信把消息库换 salt 重加密成一个新的（这里是空库）
    new = Src(tmp_path, "newmsg", b"Z" * 16, lambda c: c.execute("create table name2id(username text)"))
    new.publish(str(world.dbs / "message/message_0.db"))
    (world.dbs / "message" / "message_0.db.factory").mkdir()
    r = world.sync()
    d = r["dbs"]["message/message_0.db"]
    assert d["status"] == "salt_changed" and d["factory_present"] and not r["ok"]
    assert mpath.read_bytes() == m_before
    assert rows(world.archive, "select count(*), sum(length(raw)) from messages") == a_before
    assert r["dbs"]["session/session.db"]["status"] == "ok"        # 逐库隔离


def test_salt_reset_accepted_clears_watermark(world, tmp_path):
    world.sync()
    new = Src(tmp_path, "newmsg", b"Z" * 16, message_schema(False))
    new.conn.execute(f"DELETE FROM {mdb('wxid_bob')}")
    add_msg(new.conn, "wxid_bob", 1, 1, 3, T0 + 500, "重建后 local_id 又从 1 开始")
    add_msg(new.conn, "wxid_bob", 2, 1, 3, T0 + 501, "第二条")
    new.conn.commit()
    new.conn.execute("pragma wal_checkpoint(truncate)")
    new.enc_main = enc_db(KEY, b"Z" * 16, open(new.plain, "rb").read())
    new.publish(str(world.dbs / "message/message_0.db"))
    r = world.sync(accept_new_salt=True)
    d = r["dbs"]["message/message_0.db"]
    assert d["status"] == "ok"
    # 水位清零后重扫：同 (会话, local_id) 的旧消息不覆盖（报跳过），新的 local_id=2 追加
    assert rows(world.archive, "select text from messages where chat='wxid_bob' and local_id=1") == [("yo",)]
    assert rows(world.archive, "select text from messages where chat='wxid_bob' and local_id=2") == [("第二条",)]
    assert any("跳过" in w for w in r["warnings"])


def test_cancel(world):
    ev = threading.Event()
    ev.set()
    r = world.sync(cancel=ev)
    assert r["cancelled"] is True
    assert not os.path.exists(world.archive) or rows(world.archive, "select count(*) from messages") == [(0,)]


def test_missing_db_isolated(world):
    os.unlink(world.dbs / "message/media_0.db")
    r = world.sync()
    assert r["ok"] and "message/media_0.db" not in r["dbs"]
    os.unlink(world.dbs / "session/session.db")
    r = world.sync()
    assert "session/session.db" not in r["dbs"] and r["new_messages"] == 0


# ------------------------------------------------------------------ query

def test_query(world):
    world.sync()
    a = world.archive
    cs = q.chats(a)
    assert cs[0]["username"] == "123@chatroom"                     # 最近消息在前：群 T0+41 最新
    assert cs[-1]["username"] == "wxid_alice" or cs[-1]["username"] == "wxid_bob"
    assert cs[0]["username"] != "wxid_alice"
    byname = {c["username"]: c for c in cs}
    assert byname["wxid_alice"]["name"] == "爱丽丝" and byname["wxid_alice"]["msg_count"] == 5
    assert [c["last_time"] for c in cs] == sorted((c["last_time"] for c in cs), reverse=True)

    msgs = q.messages(a, "wxid_alice")
    assert [m["local_id"] for m in msgs] == [1, 2, 3, 4, 5]
    assert msgs[0]["sender_name"] == "Alice" or msgs[0]["sender_name"] == "爱丽丝"
    assert msgs[1]["is_self"] == 1
    assert [m["local_id"] for m in q.messages(a, "wxid_alice", limit=2)] == [4, 5]       # 最新 2 条，正序
    assert [m["local_id"] for m in q.messages(a, "wxid_alice", limit=2, before_id=4)] == [2, 3]
    assert [m["local_id"] for m in q.messages(a, "wxid_alice", since=T0 + 2, until=T0 + 4)] == [2, 3]
    one = q.message(a, "wxid_alice", 3)                               # 精确一条（清单引用用）
    assert one["local_id"] == 3 and one["chat"] == "wxid_alice"
    assert q.message(a, "wxid_alice", 99) is None
    # 显示名：精确 > 唯一包含 > 多个报候选
    assert q.resolve_chat(a, "爱丽丝") == "wxid_alice"
    assert q.resolve_chat(a, "测试") == "123@chatroom"
    assert q.resolve_chat(a, "BOB") == "wxid_bob"
    with pytest.raises(q.ChatNotFound):
        q.resolve_chat(a, "不存在的人")
    with pytest.raises(q.AmbiguousChat) as ei:
        q.resolve_chat(a, "wxid_")
    assert {c["username"] for c in ei.value.candidates} == {"wxid_alice", "wxid_bob"}

    hits = q.search(a, "HELLO")
    assert [(h["chat"], h["local_id"]) for h in hits] == [("wxid_alice", 2)]
    assert [h["local_id"] for h in q.search(a, "大家", chat="测试群")] == [2]
    assert q.search(a, "大家", chat="wxid_alice") == []
    assert q.search(a, "100%_") == []                                # 通配符按字面
    assert len(q.search(a, "o", limit=1)) == 1
    assert q.search(a, "你好", since=T0 + 5) == []
    r = q.ArchiveReader(a)
    assert r.messages("wxid_bob")[0]["text"] == "yo"


# ------------------------------------------------------------------ 包结构

def test_find_accounts(tmp_path):
    (tmp_path / "all_users").mkdir()
    (tmp_path / "wxid_a_1234" / "db_storage").mkdir(parents=True)
    (tmp_path / "junk").mkdir()
    got = wechat.find_accounts(tmp_path)
    assert [g["name"] for g in got] == ["wxid_a_1234"] and got[0]["wxid"] == "wxid_a"
    assert wechat.find_accounts(tmp_path / "nope") == []


def test_package_import_does_not_load_cryptography():
    code = ("import sys; import pybase.wechat as w; "
            "assert 'cryptography' not in sys.modules; "
            "import pybase.wechat.mirror, pybase.wechat.archive, pybase.wechat.query; "
            "assert 'cryptography' not in sys.modules; "
            "w.verify_key; print('ok')")
    env = dict(os.environ)
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env)
    assert r.returncode == 0 and "ok" in r.stdout, r.stderr


# ------------------------------------------------------------------ 性能

def test_perf_50mb(tmp_path):
    def schema(c):
        c.execute("CREATE TABLE big(id INTEGER PRIMARY KEY, body TEXT)")
        blob = os.urandom(600).hex()
        c.executemany("INSERT INTO big(body) VALUES(?)", ((blob[i % 7:] + str(i),) for i in range(40000)))
    t = time.time()
    s = Src(tmp_path, "big", b"B" * 16, schema)
    t_build = time.time() - t
    size = len(s.enc_main)
    src = str(tmp_path / "wx" / "big.db")
    s.publish(src)
    md = str(tmp_path / "mirror")
    sc.derive_keys(KEY, b"B" * 16)             # KDF 单独计，不算进镜像耗时
    t = time.time()
    r1 = mir.mirror_db(src, md, KEY)
    full = time.time() - t
    assert r1["status"] == "ok" and r1["pages_changed"] == r1["pages"]
    s.conn.executemany("INSERT INTO big(body) VALUES(?)", [("增量" + str(i),) for i in range(300)])
    s.conn.commit()
    s.publish(src)
    t = time.time()
    r2 = mir.mirror_db(src, md, KEY)
    inc = time.time() - t
    assert r2["pages_changed"] < 30 and r2["wal_frames"] > 0
    assert rows(r2["path"], "select count(*) from big") == [(40300,)]
    line = (f"wechat perf: 加密库 {size / 1e6:.1f}MB {r1['pages']} 页；全量镜像 {full:.2f}s；"
            f"增量镜像（WAL {r2['wal_frames']} 帧，重解 {r2['pages_changed']} 页）{inc:.2f}s；造库 {t_build:.1f}s")
    print(line)
    d = os.environ.get("PYBASE_TEST_REPORT_DIR")
    if d:
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "wechat-report.txt"), "a", encoding="utf-8") as f:
            f.write(line + "\n")


def test_name2id_map_handles_username_and_user_name():
    """Name2Id/name2id 两种表名 + username/user_name 两种列名都要能映射 rowid→username
    （消息库 4.x 是 Name2Id.user_name，联系人库是 name2id.username）。"""
    import sqlite3

    from pybase.wechat import archive

    for ddl, table, col in [
        ("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER)", "Name2Id", "user_name"),
        ("CREATE TABLE name2id(username TEXT PRIMARY KEY, is_session INTEGER)", "name2id", "username"),
    ]:
        c = sqlite3.connect(":memory:")
        c.execute(ddl)
        c.execute(f'INSERT INTO "{table}"("{col}", is_session) VALUES(?, 0)', ("wxid_x",))
        c.execute(f'INSERT INTO "{table}"("{col}", is_session) VALUES(?, 0)', ("wxid_y",))
        assert archive._name2id_map(c) == {1: "wxid_x", 2: "wxid_y"}
        c.close()

    # 没有 name2id 表 → 空映射，不报错
    empty = sqlite3.connect(":memory:")
    assert archive._name2id_map(empty) == {}
    empty.close()
