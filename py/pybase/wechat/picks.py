"""账号级的「清单」：短序号（w1、w2…）引用某个会话 / 某条消息 / 某个文件（12/05 phase 3 P-A）。

picks.sqlite 和 archive.sqlite 放同一个目录（账号备份的 work_dir），普通 SQLite（不加密——里面只有指针，没有聊天内容）。
表 `picks(handle TEXT 主键, kind TEXT, chat TEXT, local_id INTEGER, file_path TEXT, note TEXT, added_at REAL)`；
kind ∈ {chat, message, file}：chat 用 chat（username），message 用 chat + local_id，file 用 file_path。
序号分配 = 现有最大 N + 1（从 1 起）：删掉 w2 再 add 得到 w3，不复用旧号（引用不会指回别的东西）。
只读接口（list / get）照 query.py 用 mode=ro 打开；库文件不存在返回空 / None，不报错；add / clear 会自动建目录建库建表。
"""
from __future__ import annotations

import os
import re
import sqlite3
import time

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
_HANDLE_RE = re.compile(r"w(\d+)")
# 单调序号：记「下一个要发的号」，删了号也不往回退，序号永不复用（旧引用不会指到别的东西）。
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
    work_dir = os.fspath(work_dir)
    os.makedirs(work_dir, exist_ok=True)
    conn = sqlite3.connect(picks_path(work_dir), isolation_level=None, timeout=10)
    try:
        conn.execute(_CREATE)
        conn.execute(_CREATE_SEQ)
        conn.execute("BEGIN IMMEDIATE")           # 串行化「取号 + 插入」，并发 add 不会撞号
        row = conn.execute("SELECT v FROM pick_seq WHERE k='n'").fetchone()
        n = (row[0] if row else 0) + 1
        conn.execute("INSERT INTO pick_seq (k, v) VALUES ('n', ?) "
                     "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (n,))
        handle = f"w{n}"
        conn.execute(f"INSERT INTO picks ({_COLS}) VALUES (?,?,?,?,?,?,?)",
                     (handle, kind, chat, local_id, file_path, note or "", time.time()))
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()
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


def remove(work_dir, handle: str) -> bool:
    """删掉一个序号；真删了回 True，没有这个序号（或还没有库）回 False。"""
    path = picks_path(work_dir)
    if not os.path.exists(path):
        return False
    conn = sqlite3.connect(path)
    try:
        try:
            cur = conn.execute("DELETE FROM picks WHERE handle = ?", (handle,))
        except sqlite3.OperationalError as e:
            if "no such table" in str(e):
                return False
            raise
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def clear(work_dir):
    """清空清单（删掉全部行）。还没有库时自动建库建表。"""
    work_dir = os.fspath(work_dir)
    os.makedirs(work_dir, exist_ok=True)
    conn = sqlite3.connect(picks_path(work_dir))
    try:
        conn.execute(_CREATE)
        conn.execute("DELETE FROM picks")
        conn.commit()
    finally:
        conn.close()
