"""账号级微信分享组及旧版 w 序号清单，存于归档旁的 picks.sqlite。"""

from __future__ import annotations

import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

KINDS = ("chat", "message", "file")

NAME = "picks.sqlite"
_CREATE = """CREATE TABLE IF NOT EXISTS picks (
    handle TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    chat TEXT,
    local_id INTEGER,
    file_path TEXT,
    note TEXT NOT NULL DEFAULT '',
    added_at REAL NOT NULL
)"""
_COLS = "handle, kind, chat, local_id, file_path, note, added_at"
# 单调序号：记「最近发出的号」，删了号也不往回退，序号永不复用（旧引用不会指到别的东西）。
_CREATE_SEQ = "CREATE TABLE IF NOT EXISTS pick_seq (k TEXT PRIMARY KEY, v INTEGER NOT NULL)"


def picks_path(work_dir) -> str:
    """清单库的路径：work_dir/picks.sqlite（work_dir 是账号备份目录）。"""
    return os.path.join(os.fspath(work_dir), NAME)


def _open_ro(work_dir):
    """只读打开（照 query.py 的 mode=ro）；库文件不存在回 None。"""
    path = picks_path(work_dir)
    if not os.path.exists(path):
        return None
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _select(conn, sql, args=()):
    """跑一条查询；库是空的（表还没建）当没查到，不报错。注意本模块的 list 遮蔽了内建，别用内建 list()。"""
    try:
        return conn.execute(sql, args).fetchall()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e):
            return []
        raise


def add(work_dir, kind: str, *, chat=None, local_id=None, file_path=None, note="") -> str:
    """登记一条，分配一个单调递增、永不复用的序号（w1、w2…；删了号也不回退，旧引用不会指到别的东西），
    返回序号。并发 add 用 BEGIN IMMEDIATE 串行，不会撞到同一个号。kind 不对抛 ValueError。"""
    if kind not in KINDS:
        raise ValueError(f"kind 要是 {' / '.join(KINDS)} 之一：{kind!r}")
    with _transaction(work_dir) as conn:
        conn.execute(_CREATE)
        conn.execute(_CREATE_SEQ)
        # 旧库可能早于 pick_seq。已有的 w 序号也不能复用。
        if conn.execute("SELECT 1 FROM pick_seq WHERE k = 'n'").fetchone() is None:
            highest = conn.execute("SELECT max(CAST(substr(handle, 2) AS INTEGER)) FROM picks "
                                   "WHERE handle GLOB 'w[0-9]*'").fetchone()[0]
            conn.execute("INSERT INTO pick_seq VALUES ('n', ?)", (highest or 0,))
        handle = f"w{_next_id(conn, 'n')}"
        row = dict(handle=handle, kind=kind, chat=chat, local_id=local_id, file_path=file_path,
                   note=note or "", added_at=time.time())
        conn.execute(f"INSERT INTO picks ({_COLS}) VALUES (?,?,?,?,?,?,?)", tuple(row.values()))
        if _migrated(conn):
            known = {r[0] for r in conn.execute(
                "SELECT DISTINCT chat_username FROM pick_group WHERE chat_username <> ''")}
            file_chats = _legacy_file_chats(work_dir, [row])
            username = _legacy_chat(row, known, file_chats)
            group = conn.execute("SELECT gid FROM pick_group WHERE chat_username = ? ORDER BY gid LIMIT 1",
                                 (username,)).fetchone()
            gid = group[0] if group else _create_group(conn, username)["gid"]
            _copy_legacy_member(conn, gid, row)
    return handle


def list(work_dir) -> list[dict]:
    """全部清单项，按加入时间升序；还没有库（或表）返回 []。"""
    conn = _open_ro(work_dir)
    if conn is None:
        return []
    try:
        return [dict(r) for r in _select(conn, f"SELECT {_COLS} FROM picks ORDER BY added_at, handle")]
    finally:
        conn.close()


def get(work_dir, handle: str):
    """按序号取一项；没有库 / 没有这个序号返回 None。"""
    conn = _open_ro(work_dir)
    if conn is None:
        return None
    try:
        rows = _select(conn, f"SELECT {_COLS} FROM picks WHERE handle = ?", (handle,))
    finally:
        conn.close()
    return dict(rows[0]) if rows else None


def group_chat_for_handle(work_dir, handle: str) -> str | None:
    """读取旧序号迁移后所在组的会话，兼容尚未迁移的清单。"""
    conn = _open_ro(work_dir)
    if conn is None:
        return None
    with closing(conn):
        rows = _select(conn, "SELECT g.chat_username FROM pick_member m JOIN pick_group g USING (gid) "
                             "WHERE m.legacy_handle = ?", (handle,))
    return (rows[0][0] or None) if rows else None


def remove(work_dir, handle: str) -> bool:
    """删掉一个序号；真删了回 True，没有这个序号（或还没有库）回 False。"""
    path = picks_path(work_dir)
    if not os.path.exists(path):
        return False
    with _transaction(work_dir) as conn:
        if not _has_table(conn, "picks"):
            return False
        if _migrated(conn):
            conn.execute("DELETE FROM pick_member WHERE legacy_handle = ?", (handle,))
        return conn.execute("DELETE FROM picks WHERE handle = ?", (handle,)).rowcount > 0


def clear(work_dir):
    """清空旧版清单及其对应成员。"""
    with _transaction(work_dir) as conn:
        conn.execute(_CREATE)
        if _migrated(conn):
            conn.execute("DELETE FROM pick_member WHERE legacy_handle IS NOT NULL")
        conn.execute("DELETE FROM picks")


_CREATE_GROUP = """CREATE TABLE IF NOT EXISTS pick_group (
    gid INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    chat_username TEXT NOT NULL,
    created_at INTEGER NOT NULL
)"""
_CREATE_MEMBER = """CREATE TABLE IF NOT EXISTS pick_member (
    gid INTEGER NOT NULL REFERENCES pick_group(gid) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('message', 'file', 'chat')),
    local_id INTEGER,
    file_path TEXT,
    note TEXT NOT NULL DEFAULT '',
    added_at REAL NOT NULL,
    legacy_handle TEXT UNIQUE
)"""
_GROUPS_SQL = """SELECT g.gid, g.name, g.chat_username, count(m.gid) AS count, g.created_at
                 FROM pick_group g LEFT JOIN pick_member m USING (gid)
                 GROUP BY g.gid ORDER BY g.gid"""
_MEMBER_COLS = "kind, local_id, file_path, note, added_at"
_MEMBER_SQL = f"SELECT {_MEMBER_COLS} FROM pick_member WHERE gid = ? ORDER BY added_at, rowid"
_MEMBER_MATCH = "gid = ? AND kind = ? AND local_id IS ? AND file_path IS ?"


@contextmanager
def _transaction(work_dir):
    os.makedirs(work_dir, exist_ok=True)
    with closing(sqlite3.connect(picks_path(work_dir), timeout=10)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn


def _next_id(conn, key):
    row = conn.execute("SELECT v FROM pick_seq WHERE k = ?", (key,)).fetchone()
    number = (row[0] if row else 0) + 1
    conn.execute("INSERT INTO pick_seq (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                 (key, number))
    return number


def _has_table(conn, table):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() is not None


def _migrated(conn):
    return _has_table(conn, "pick_seq") and conn.execute(
        "SELECT 1 FROM pick_seq WHERE k = 'groups_migrated'").fetchone() is not None


def _create_group(conn, username, name=None):
    gid = _next_id(conn, "g")
    name = name if name is not None else f"分享{gid}"
    conn.execute("INSERT INTO pick_group VALUES (?, ?, ?, ?)", (gid, name, username, int(time.time())))
    return {"gid": gid, "name": name, "chat_username": username}


def _legacy_file_chats(work_dir, rows):
    # 旧 GUI 勾选媒体消息时另外写一条 file，没带 chat。批量用归档的路径找原会话。
    paths = sorted({r["file_path"] for r in rows if r["kind"] == "file" and not r["chat"] and r["file_path"]})
    archive = Path(work_dir, "archive.sqlite")
    matches = {}
    if paths and archive.is_file():
        with closing(sqlite3.connect(archive.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            for start in range(0, len(paths), 500):
                batch = paths[start:start + 500]
                placeholders = ",".join("?" for _ in batch)
                for path, chat in _select(db, f"SELECT DISTINCT media_path, chat FROM messages "
                                          f"WHERE media_path IN ({placeholders}) AND chat <> ''", batch):
                    matches.setdefault(path, set()).add(chat)
    return matches


def _legacy_chat(row, known, file_chats):
    if row["chat"]:
        return row["chat"]
    matches = file_chats.get(row["file_path"]) if row["kind"] == "file" else None
    if matches and len(matches) == 1:
        return next(iter(matches))
    # 路径重名时优先旧清单中唯一匹配的会话。没有可用线索就保留在未归属组。
    candidates = known & matches if matches else known
    return next(iter(candidates)) if len(candidates) == 1 else ""


def _copy_legacy_member(conn, gid, row):
    kind = row["kind"]
    conn.execute(f"INSERT INTO pick_member (gid, {_MEMBER_COLS}, legacy_handle) VALUES (?,?,?,?,?,?,?)",
                 (gid, kind, row["local_id"] if kind == "message" else None,
                  row["file_path"] if kind == "file" else None, row["note"], row["added_at"], row["handle"]))


@contextmanager
def _group_db(work_dir):
    with _transaction(work_dir) as conn:
        if not _migrated(conn):
            conn.execute(_CREATE)
            conn.execute(_CREATE_SEQ)
            conn.execute(_CREATE_GROUP)
            conn.execute(_CREATE_MEMBER)
            conn.execute("CREATE INDEX IF NOT EXISTS pick_member_gid ON pick_member(gid)")
            rows = conn.execute(f"SELECT {_COLS} FROM picks ORDER BY added_at, handle").fetchall()
            known = {r["chat"] for r in rows if r["chat"]}
            file_chats = _legacy_file_chats(work_dir, rows)
            gids = {}
            for row in rows:
                username = _legacy_chat(row, known, file_chats)
                if username not in gids:
                    gids[username] = _create_group(conn, username)["gid"]
                _copy_legacy_member(conn, gids[username], row)
            conn.execute("INSERT INTO pick_seq (k, v) VALUES ('groups_migrated', 1)")
        yield conn


def _name(name):
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 100:
        raise ValueError("组名须为 1 至 100 个字符")
    return name.strip()


def _check_gid(conn, gid):
    if type(gid) is not int or not 0 < gid < 2**63:
        raise ValueError("gid 要是正整数")
    if conn.execute("SELECT 1 FROM pick_group WHERE gid = ?", (gid,)).fetchone() is None:
        raise ValueError("分享组不存在")


def _member_key(gid, kind, local_id, file_path):
    if kind not in KINDS:
        raise ValueError("kind 要是 chat、message 或 file")
    if kind == "message":
        if type(local_id) is not int or not -(2**63) <= local_id < 2**63:
            raise ValueError("message 成员需要整数 local_id")
        return gid, kind, local_id, None
    if kind == "file":
        if not isinstance(file_path, str) or not file_path.strip() or "\0" in file_path:
            raise ValueError("file 成员需要有效的 file_path")
        return gid, kind, None, file_path
    return gid, kind, None, None


def create_group(work_dir, chat_username, name=None) -> dict:
    if not isinstance(chat_username, str) or not chat_username.strip():
        raise ValueError("缺少会话 username")
    name = _name(name) if name is not None else None
    with _group_db(work_dir) as conn:
        return _create_group(conn, chat_username.strip(), name)


def list_groups(work_dir) -> list[dict]:
    if not os.path.isfile(picks_path(work_dir)):
        return []
    with _group_db(work_dir) as conn:
        return [dict(row) for row in conn.execute(_GROUPS_SQL)]


def group_snapshot(work_dir) -> list[dict]:
    """为同步在同一事务内读取各组及其成员。"""
    if not os.path.isfile(picks_path(work_dir)):
        return []
    with _group_db(work_dir) as conn:
        return [dict(row, members=[dict(m) for m in conn.execute(_MEMBER_SQL, (row["gid"],))])
                for row in conn.execute(_GROUPS_SQL)]


def rename_group(work_dir, gid, name) -> bool:
    name = _name(name)
    with _group_db(work_dir) as conn:
        _check_gid(conn, gid)
        return conn.execute("UPDATE pick_group SET name = ? WHERE gid = ?", (name, gid)).rowcount > 0


def delete_group(work_dir, gid) -> bool:
    with _group_db(work_dir) as conn:
        _check_gid(conn, gid)
        conn.execute("DELETE FROM picks WHERE handle IN (SELECT legacy_handle FROM pick_member WHERE gid = ?)", (gid,))
        return conn.execute("DELETE FROM pick_group WHERE gid = ?", (gid,)).rowcount > 0


def list_members(work_dir, gid) -> list[dict]:
    with _group_db(work_dir) as conn:
        _check_gid(conn, gid)
        return [dict(row) for row in conn.execute(_MEMBER_SQL, (gid,))]


def add_member(work_dir, gid, kind, local_id=None, file_path=None, note="") -> bool:
    key = _member_key(gid, kind, local_id, file_path)
    if not isinstance(note, str):
        raise ValueError("note 要是字符串")
    with _group_db(work_dir) as conn:
        _check_gid(conn, gid)
        if conn.execute(f"SELECT 1 FROM pick_member WHERE {_MEMBER_MATCH}", key).fetchone() is None:
            conn.execute(f"INSERT INTO pick_member (gid, {_MEMBER_COLS}) VALUES (?,?,?,?,?,?)",
                         (*key, note, time.time()))
        return True


def remove_member(work_dir, gid, kind, local_id=None, file_path=None) -> bool:
    key = _member_key(gid, kind, local_id, file_path)
    with _group_db(work_dir) as conn:
        _check_gid(conn, gid)
        conn.execute(f"DELETE FROM picks WHERE handle IN (SELECT legacy_handle FROM pick_member WHERE {_MEMBER_MATCH})",
                     key)
        return conn.execute(f"DELETE FROM pick_member WHERE {_MEMBER_MATCH}", key).rowcount > 0
