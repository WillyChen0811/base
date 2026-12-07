"""只增不减的聊天归档（一份 SQLite）。

- 消息按 (会话, local_id) 去重追加，已在归档里的不改；微信里删掉的照样留着
  （撤回/修改不追踪）。归档表上有触发器，UPDATE/DELETE messages 直接报错
- 会话表、联系人、群成员按最新覆盖（只增补/更新，不因微信里消失而删除；群成员以最新一次为准）
- 增量靠 local_id 水位（按 源库+分表），水位与消息同一事务提交
- 源库 salt 变了且调用方确认重建后，该源的水位清零（local_id 会从头开始）

表结构与字段语义参考 wang2032/wechat-macos-reverse (MIT) 的 docs/REVERSE_ENGINEERING.md。
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
import time
from html import unescape

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS sources(src TEXT PRIMARY KEY, salt TEXT, gen INTEGER, updated INTEGER);
CREATE TABLE IF NOT EXISTS chats(
  username TEXT PRIMARY KEY, kind TEXT, type INTEGER, unread_count INTEGER, summary TEXT,
  last_timestamp INTEGER, sort_timestamp INTEGER, last_msg_type INTEGER, last_msg_sender TEXT,
  updated INTEGER);
CREATE TABLE IF NOT EXISTS contacts(
  username TEXT PRIMARY KEY, alias TEXT, remark TEXT, nick_name TEXT, display_name TEXT,
  local_type INTEGER, updated INTEGER);
CREATE TABLE IF NOT EXISTS group_members(
  room TEXT, member TEXT, updated INTEGER, PRIMARY KEY(room, member));
CREATE TABLE IF NOT EXISTS messages(
  chat TEXT NOT NULL, local_id INTEGER NOT NULL, server_id INTEGER, create_time INTEGER,
  local_type INTEGER, base_type INTEGER, sort_seq INTEGER,
  sender TEXT, is_self INTEGER, text TEXT, raw BLOB, ct INTEGER,
  media_kind TEXT, media_name TEXT, media_path TEXT, src TEXT,
  PRIMARY KEY(chat, local_id));
CREATE INDEX IF NOT EXISTS messages_chat_time ON messages(chat, create_time);
CREATE INDEX IF NOT EXISTS messages_time ON messages(create_time);
CREATE TABLE IF NOT EXISTS watermark(src TEXT, tbl TEXT, last_id INTEGER, PRIMARY KEY(src, tbl));
CREATE TABLE IF NOT EXISTS raw_tables(src TEXT, tbl TEXT, archive_table TEXT, last_rowid INTEGER,
  PRIMARY KEY(src, tbl));
CREATE TRIGGER IF NOT EXISTS messages_no_update BEFORE UPDATE ON messages
  BEGIN SELECT RAISE(ABORT, 'archive is append-only'); END;
CREATE TRIGGER IF NOT EXISTS messages_no_delete BEFORE DELETE ON messages
  BEGIN SELECT RAISE(ABORT, 'archive is append-only'); END;
"""

BATCH = 2000
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


class ZstdUnavailable(RuntimeError):
    """正文是 zstd 压缩的，但 compression.zstd / zstandard / 系统 libzstd 都用不了。"""


# ---------------------------------------------------------------- zstd

def _backend_stdlib():
    from compression import zstd            # Python 3.14+
    return zstd.decompress


def _backend_zstandard():
    import zstandard

    def dec(b: bytes) -> bytes:
        return zstandard.ZstdDecompressor().decompressobj().decompress(b)
    return dec


def _backend_ctypes():
    import ctypes
    import ctypes.util
    cands = [ctypes.util.find_library("zstd"), "/opt/homebrew/lib/libzstd.1.dylib",
             "/usr/local/lib/libzstd.1.dylib", "libzstd.so.1"]
    lib = None
    for c in cands:
        if not c:
            continue
        try:
            lib = ctypes.CDLL(c)
            break
        except OSError:
            continue
    if lib is None:
        raise ImportError("找不到系统 libzstd")
    lib.ZSTD_getFrameContentSize.restype = ctypes.c_ulonglong
    lib.ZSTD_getFrameContentSize.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
    lib.ZSTD_decompress.restype = ctypes.c_size_t
    lib.ZSTD_decompress.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t]
    lib.ZSTD_isError.restype = ctypes.c_uint
    lib.ZSTD_isError.argtypes = [ctypes.c_size_t]

    def dec(b: bytes) -> bytes:
        size = lib.ZSTD_getFrameContentSize(b, len(b))
        if size >= 2 ** 63:                  # 未知大小：倍增重试
            cap = max(1 << 16, len(b) * 8)
            while cap <= (1 << 28):
                buf = ctypes.create_string_buffer(cap)
                n = lib.ZSTD_decompress(buf, cap, b, len(b))
                if not lib.ZSTD_isError(n):
                    return buf.raw[:n]
                cap *= 4
            raise ValueError("zstd 解压失败（输出超限）")
        buf = ctypes.create_string_buffer(int(size) or 1)
        n = lib.ZSTD_decompress(buf, int(size), b, len(b))
        if lib.ZSTD_isError(n):
            raise ValueError("zstd 解压失败")
        return buf.raw[:n]
    return dec


_BACKENDS = (_backend_stdlib, _backend_zstandard, _backend_ctypes)
_decompressor = None


def _get_decompressor():
    """顺序尝试 compression.zstd(3.14+) → zstandard → ctypes 调系统 libzstd。"""
    global _decompressor
    if _decompressor is None:
        for make in _BACKENDS:
            try:
                _decompressor = make()
                break
            except (ImportError, OSError, AttributeError):
                continue
        else:
            raise ZstdUnavailable(
                "聊天正文是 zstd 压缩的，但没有可用的解压器：请用 Python 3.14+，"
                "或 pip install zstandard，或安装系统 libzstd（macOS: brew install zstd）")
    return _decompressor


def zstd_decompress(b: bytes) -> bytes:
    return _get_decompressor()(bytes(b))


# ---------------------------------------------------------------- 文本抽取

_TYPE_LABEL = {3: "[图片]", 34: "[语音]", 43: "[视频]", 47: "[表情]", 48: "[位置]", 50: "[通话]"}
_TAGS = re.compile(r"<[^>]+>")


def _tag(body: str, name: str) -> str | None:
    m = re.search(rf"<{name}>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</{name}>", body, re.S)
    return unescape(m.group(1).strip()) if m else None


def _attr(body: str, name: str) -> str | None:
    m = re.search(rf'\b{name}="([^"]*)"', body)
    return unescape(m.group(1)) if m else None


def _month(ts: int) -> str:
    return time.strftime("%Y-%m", time.localtime(ts or 0))


def extract(base_type: int, body: str, create_time: int) -> tuple[str, str | None, str | None, str | None]:
    """返回 (文本, media_kind, media_name, media_path)。
    文件/视频本来就是明文，只记文件名/猜测路径（msg/file|video/YYYY-MM/…，相对账号目录）；
    解析不出来就留空，原文在 raw 里。图片 .dat 二期不做。"""
    body = body or ""
    if base_type == 1:
        return body, None, None, None
    if base_type == 49:
        title = _tag(body, "title") or ""
        if _tag(body, "type") == "6":
            name = title or None
            path = f"msg/file/{_month(create_time)}/{title}" if title else None
            return title, "file", name, path
        return title, None, None, None
    if base_type == 43:
        md5 = _attr(body, "md5") or _attr(body, "newmd5")
        if md5 and re.fullmatch(r"[0-9A-Za-z]{8,64}", md5):
            return "[视频]", "video", md5 + ".mp4", f"msg/video/{_month(create_time)}/{md5}.mp4"
        return "[视频]", "video", None, None
    if base_type == 3:
        return "[图片]", "image", None, None
    if base_type == 34:
        return "[语音]", "voice", None, None
    if base_type == 48:
        label = _attr(body, "poiname") or _attr(body, "label") or ""
        return "[位置]" + (" " + label if label else ""), None, None, None
    if base_type == 10000:
        return _TAGS.sub("", unescape(body)).strip(), None, None, None
    return _TYPE_LABEL.get(base_type, ""), None, None, None


_SENDER = re.compile(r"^([A-Za-z0-9_@.\-]{1,64}):\n", re.S)


def split_group_sender(body: str, mapped: str) -> tuple[str, str]:
    """群消息正文前缀 `wxid:\\n`：和 Name2Id 映射一致就剥；映射不到时按 wxid 形态剥。返回 (发送者, 正文)。"""
    if body.startswith("<"):
        return "", body
    m = _SENDER.match(body)
    if not m:
        return "", body
    head = m.group(1)
    if head == mapped or not mapped:
        return head, body[m.end():]
    return "", body


def file_metadata(body: str) -> dict[str, str | int | None]:
    """从文件消息读取 appmsg 级 MD5 及附件大小、扩展名。

    用本模块现有的正则 _tag 取字段，不引 XML 解析器——消息体是联系人可控的半可信内容，
    xml.etree 对实体膨胀（billion laughs）不安全。md5 取 appmsg 的直接子节点：先把 <appattach>
    整块剔掉再找 <md5>，这样 appattach 里的 emoticonmd5 或诱饵 md5 不会被误取；totallen /
    fileext 从 appattach 块内取。"""
    body = body or ""
    meta: dict[str, str | int | None] = {"md5": None, "size": None, "ext": None}
    attach = re.search(r"<appattach>.*?</appattach>", body, re.S)
    attach_body = attach.group(0) if attach else ""
    outside = body.replace(attach_body, "", 1) if attach_body else body
    md5 = (_tag(outside, "md5") or "").strip()
    if re.fullmatch(r"[0-9a-fA-F]{32}", md5):
        meta["md5"] = md5.lower()
    try:
        meta["size"] = int((_tag(attach_body, "totallen") or "").strip())
    except ValueError:
        pass
    meta["ext"] = (_tag(attach_body, "fileext") or "").strip() or None
    return meta


# ---------------------------------------------------------------- 归档

def _tf(b: bytes):
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        return bytes(b)


def open_src(path) -> sqlite3.Connection:
    """只读打开明文镜像，文本列解不了 UTF-8 就保留 bytes。"""
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    c.text_factory = _tf
    return c


def _cols(conn, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _name2id_map(conn) -> dict:
    """rowid → username。表名可能是 name2id 或 Name2Id，用户名列可能是 username 或 user_name
    （消息库是 Name2Id.user_name，联系人库是 name2id.username），都按真实 schema 识别，别写死
    —— 写死哪个都会在另一种库上 no such column 整库归档失败。"""
    table = next((r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                  if r[0].lower() == "name2id"), None)
    if table is None:
        return {}
    col = next((c for c in _cols(conn, table) if c.lower() in ("username", "user_name")), None)
    if col is None:
        return {}
    return {i: u for i, u in conn.execute(f"SELECT rowid, {_q(col)} FROM {_q(table)}")
            if isinstance(u, str)}


def _display(remark, nick, alias, username) -> str:
    for v in (remark, nick, alias):
        if isinstance(v, str) and v:
            return v
    return username


class Archive:
    def __init__(self, path):
        self.path = str(path)
        self.conn = sqlite3.connect(self.path)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    # --- 源登记 / 水位
    def source_info(self, src: str):
        r = self.conn.execute("SELECT salt, gen FROM sources WHERE src=?", (src,)).fetchone()
        return {"salt": r[0], "gen": r[1]} if r else None

    def _begin_source(self, src: str, salt: str | None) -> None:
        """salt 与登记的不同 = 源库重建过：local_id 从头来，水位清零。"""
        old = self.source_info(src)
        if old and salt and old["salt"] and old["salt"] != salt:
            self.conn.execute("DELETE FROM watermark WHERE src=?", (src,))
            self.conn.execute("DELETE FROM raw_tables WHERE src=?", (src,))

    def _end_source(self, src, salt, gen) -> None:
        self.conn.execute(
            "INSERT INTO sources(src,salt,gen,updated) VALUES(?,?,?,?) "
            "ON CONFLICT(src) DO UPDATE SET salt=excluded.salt, gen=excluded.gen, updated=excluded.updated",
            (src, salt, gen, int(time.time())))

    def needs_archive(self, src: str, gen: int, salt: str | None) -> bool:
        info = self.source_info(src)
        return not info or info["gen"] != gen or (salt and info["salt"] != salt)

    def set_meta(self, k, v):
        self.conn.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))

    def get_meta(self, k, default=None):
        r = self.conn.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return r[0] if r else default

    # --- 联系人/会话/群成员（最新覆盖）
    def update_contacts(self, src_path, src: str, salt, gen) -> dict:
        s = open_src(src_path)
        try:
            self._begin_source(src, salt)
            now = int(time.time())
            cols = set(_cols(s, "contact"))
            want = [c for c in ("username", "alias", "remark", "nick_name", "local_type", "id") if c in cols]
            rows = s.execute(f"SELECT {','.join(want)} FROM contact").fetchall()
            idmap, n = {}, 0
            for r in rows:
                d = dict(zip(want, r))
                u = d.get("username")
                if not isinstance(u, str) or not u:
                    continue
                if "id" in d:
                    idmap[d["id"]] = u
                self.conn.execute(
                    "INSERT INTO contacts(username,alias,remark,nick_name,display_name,local_type,updated) "
                    "VALUES(?,?,?,?,?,?,?) ON CONFLICT(username) DO UPDATE SET alias=excluded.alias,"
                    "remark=excluded.remark,nick_name=excluded.nick_name,display_name=excluded.display_name,"
                    "local_type=excluded.local_type,updated=excluded.updated",
                    (u, d.get("alias"), d.get("remark"), d.get("nick_name"),
                     _display(d.get("remark"), d.get("nick_name"), d.get("alias"), u),
                     d.get("local_type"), now))
                n += 1
            members = self._group_members(s, idmap, now)
            self._end_source(src, salt, gen)
            self.conn.commit()
            return {"contacts": n, "group_members": members}
        except BaseException:
            self.conn.rollback()
            raise
        finally:
            s.close()

    def _group_members(self, s, idmap, now) -> int:
        """群成员（表结构按 4.x 常见形态推断，待真机确认）：chatroom_member(room_id, member_id)，
        room_id 先按 chat_room.id 再按 contact.id 解析，member_id 按 contact.id（再按 name2id.rowid）。"""
        tables = {r[0] for r in s.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "chatroom_member" not in tables:
            return 0
        cols = set(_cols(s, "chatroom_member"))
        if not {"room_id", "member_id"} <= cols:
            return 0
        rooms = {}
        if "chat_room" in tables and {"id", "username"} <= set(_cols(s, "chat_room")):
            rooms = {i: u for i, u in s.execute("SELECT id, username FROM chat_room") if isinstance(u, str)}
        n2i = _name2id_map(s)
        by_room: dict[str, set] = {}
        for rid, mid in s.execute("SELECT room_id, member_id FROM chatroom_member"):
            room = rooms.get(rid) or idmap.get(rid)
            mem = idmap.get(mid) or n2i.get(mid)
            if room and mem:
                by_room.setdefault(room, set()).add(mem)
        total = 0
        for room, mems in by_room.items():
            self.conn.execute("DELETE FROM group_members WHERE room=?", (room,))
            self.conn.executemany("INSERT INTO group_members(room,member,updated) VALUES(?,?,?)",
                                  [(room, m, now) for m in mems])
            total += len(mems)
        return total

    def update_sessions(self, src_path, src: str, salt, gen) -> dict:
        s = open_src(src_path)
        try:
            self._begin_source(src, salt)
            now = int(time.time())
            have = _cols(s, "SessionTable")
            names = ["username", "type", "unread_count", "summary", "last_timestamp",
                     "sort_timestamp", "last_msg_type", "last_msg_sender"]
            sel = [c if c in have else "NULL" for c in names]
            n = 0
            for r in s.execute(f"SELECT {','.join(sel)} FROM SessionTable"):
                u = r[0]
                if not isinstance(u, str) or not u:
                    continue
                summ = r[3] if isinstance(r[3], str) else None
                self.conn.execute(
                    "INSERT INTO chats(username,kind,type,unread_count,summary,last_timestamp,sort_timestamp,"
                    "last_msg_type,last_msg_sender,updated) VALUES(?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(username) DO UPDATE SET kind=excluded.kind,type=excluded.type,"
                    "unread_count=excluded.unread_count,summary=excluded.summary,"
                    "last_timestamp=excluded.last_timestamp,sort_timestamp=excluded.sort_timestamp,"
                    "last_msg_type=excluded.last_msg_type,last_msg_sender=excluded.last_msg_sender,"
                    "updated=excluded.updated",
                    (u, chat_kind(u), r[1], r[2], summ, r[4], r[5], r[6],
                     r[7] if isinstance(r[7], str) else None, now))
                n += 1
            self._end_source(src, salt, gen)
            self.conn.commit()
            return {"chats": n}
        except BaseException:
            self.conn.rollback()
            raise
        finally:
            s.close()

    def known_usernames(self) -> set:
        us = {r[0] for r in self.conn.execute("SELECT username FROM chats")}
        us |= {r[0] for r in self.conn.execute("SELECT username FROM contacts")}
        us |= {r[0] for r in self.conn.execute("SELECT DISTINCT chat FROM messages")}
        return us

    # --- 消息
    def append_messages(self, src_path, src: str, salt, gen, me: str, cancel=None) -> dict:
        """从明文镜像的 message_N.db 把水位之后的新消息追加进归档。
        整个库一个事务：中途出错（如缺 zstd）全部回滚，水位不动，下轮重来。"""
        s = open_src(src_path)
        added = skipped = unresolved = 0
        try:
            self._begin_source(src, salt)
            id2user = _name2id_map(s)
            md5map = {hashlib.md5(u.encode()).hexdigest(): u
                      for u in (self.known_usernames() | set(id2user.values()))}
            tables = [r[0] for r in s.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg\\_%' ESCAPE '\\'")]
            for tbl in tables:
                if cancel is not None and cancel.is_set():
                    raise InterruptedError("cancelled")
                digest = tbl[4:].lower()
                chat = md5map.get(digest)
                if chat is None:
                    chat, unresolved = "md5:" + digest, unresolved + 1
                a, k = self._append_table(s, tbl, src, chat, id2user, me)
                added, skipped = added + a, skipped + k
            self._end_source(src, salt, gen)
            self.conn.commit()
            return {"new_messages": added, "dedup_skipped": skipped, "unresolved_chats": unresolved}
        except BaseException:
            self.conn.rollback()
            raise
        finally:
            s.close()

    def _append_table(self, s, tbl, src, chat, id2user, me) -> tuple[int, int]:
        row = self.conn.execute("SELECT last_id FROM watermark WHERE src=? AND tbl=?", (src, tbl)).fetchone()
        last = row[0] if row else 0
        have = set(_cols(s, tbl))
        need = ["local_id", "server_id", "local_type", "sort_seq", "real_sender_id", "create_time",
                "message_content", "WCDB_CT_message_content"]
        sel = ",".join(_q(c) if c in have else "NULL" for c in need)
        is_group = chat.endswith("@chatroom")
        cur = s.execute(f"SELECT {sel} FROM {_q(tbl)} WHERE local_id > ? ORDER BY local_id", (last,))
        added = skipped = 0
        top = last
        while True:
            rows = cur.fetchmany(BATCH)
            if not rows:
                break
            out = []
            for lid, sid, ltype, seq, rsid, ctime, content, ct in rows:
                raw = _raw_bytes(content, ct)
                body = raw.decode("utf-8", "replace")
                mapped = id2user.get(rsid, "")
                sender = mapped
                if is_group:
                    pre, body = split_group_sender(body, mapped)
                    sender = pre or mapped
                base = int(ltype or 0) & 0xFFFFFFFF
                text, mk, mn, mp = extract(base, body, ctime or 0)
                is_self = 1 if (sender and sender == me) else 0
                out.append((chat, lid, sid, ctime, ltype, base, seq, sender or None, is_self, text,
                            raw, ct, mk, mn, mp, src))
                top = max(top, lid)
            before = self.conn.total_changes
            self.conn.executemany(
                "INSERT OR IGNORE INTO messages(chat,local_id,server_id,create_time,local_type,base_type,"
                "sort_seq,sender,is_self,text,raw,ct,media_kind,media_name,media_path,src) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", out)
            ins = self.conn.total_changes - before
            added += ins
            skipped += len(out) - ins
        self.conn.execute(
            "INSERT INTO watermark(src,tbl,last_id) VALUES(?,?,?) "
            "ON CONFLICT(src,tbl) DO UPDATE SET last_id=excluded.last_id", (src, tbl, top))
        if added:
            self.conn.execute("INSERT OR IGNORE INTO chats(username,kind,updated) VALUES(?,?,?)",
                              (chat, chat_kind(chat), int(time.time())))
        return added, skipped

    # --- 媒体库：通用「原样搬整表新增行」
    def append_raw_tables(self, src_path, src: str, salt, gen, stem: str, cancel=None) -> dict:
        """media_N.db 里的表结构没在真机确认过（语音大概在 VoiceInfo），所以通用处理：
        每张表按 rowid 水位，把新增行原样追加到归档的 raw_<库名>__<表名>（列同源表 + _rowid）。
        单表出错记入 errors，不影响其它表。"""
        s = open_src(src_path)
        added, errors = 0, []
        try:
            self._begin_source(src, salt)
            tables = [r[0] for r in s.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'")]
            for tbl in tables:
                if cancel is not None and cancel.is_set():
                    raise InterruptedError("cancelled")
                try:
                    added += self._copy_table(s, src, stem, tbl)
                except sqlite3.Error as e:
                    errors.append(f"{tbl}: {e}")
            self._end_source(src, salt, gen)
            self.conn.commit()
            return {"raw_rows": added, "tables": len(tables), "errors": errors}
        except BaseException:
            self.conn.rollback()
            raise
        finally:
            s.close()

    def _copy_table(self, s, src, stem, tbl) -> int:
        cols = _cols(s, tbl)
        if not cols:
            return 0
        at = "raw_" + re.sub(r"\W", "_", stem) + "__" + re.sub(r"\W", "_", tbl)
        self.conn.execute(f"CREATE TABLE IF NOT EXISTS {_q(at)}(_rowid INTEGER PRIMARY KEY)")
        mine = set(_cols(self.conn, at))
        for c in cols:
            if c not in mine and c != "_rowid":
                self.conn.execute(f"ALTER TABLE {_q(at)} ADD COLUMN {_q(c)}")
        r = self.conn.execute("SELECT last_rowid FROM raw_tables WHERE src=? AND tbl=?", (src, tbl)).fetchone()
        last = r[0] if r else 0
        cur = s.execute(f"SELECT rowid, {','.join(map(_q, cols))} FROM {_q(tbl)} WHERE rowid > ? ORDER BY rowid",
                        (last,))
        ins = f"INSERT OR IGNORE INTO {_q(at)}(_rowid,{','.join(map(_q, cols))}) VALUES({','.join('?' * (len(cols) + 1))})"
        n, top = 0, last
        while True:
            rows = cur.fetchmany(BATCH)
            if not rows:
                break
            before = self.conn.total_changes
            self.conn.executemany(ins, rows)
            n += self.conn.total_changes - before
            top = max(top, rows[-1][0])
        self.conn.execute(
            "INSERT INTO raw_tables(src,tbl,archive_table,last_rowid) VALUES(?,?,?,?) "
            "ON CONFLICT(src,tbl) DO UPDATE SET archive_table=excluded.archive_table,last_rowid=excluded.last_rowid",
            (src, tbl, at, top))
        return n


def chat_kind(username: str) -> str:
    if username.endswith("@chatroom"):
        return "group"
    if username.startswith("gh_"):
        return "official"
    return "person"


def _raw_bytes(content, ct) -> bytes:
    """message_content → 解压后的原始字节。WCDB_CT=4 且是 zstd 帧才解压；
    单条解压失败（坏数据）保留原字节，缺解压器则抛 ZstdUnavailable（整库回滚等条件满足再来）。"""
    if content is None:
        return b""
    b = content if isinstance(content, bytes) else content.encode("utf-8", "surrogatepass")
    if ct == 4 and b.startswith(ZSTD_MAGIC):
        try:
            return zstd_decompress(b)
        except ZstdUnavailable:
            raise
        except Exception:
            return b
    return b
