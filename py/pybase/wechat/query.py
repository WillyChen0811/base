"""只读查询归档。返回 dict 列表，时间都是 Unix 秒。

每个函数第一个参数是归档文件路径；也可以用 `ArchiveReader(path)` 省掉这个参数。
`chat` 可传 username 或显示名：精确（username 或显示名全等）优先，其次唯一的包含匹配；
匹配到多个抛 AmbiguousChat（.candidates 是候选会话列表），一个都没有抛 ChatNotFound。
"""
from __future__ import annotations

import sqlite3
from contextlib import closing

from .archive import file_metadata


class ChatNotFound(LookupError):
    pass


class AmbiguousChat(LookupError):
    def __init__(self, query, candidates):
        super().__init__(f"{query!r} 匹配到 {len(candidates)} 个会话")
        self.query = query
        self.candidates = candidates


def _open(path) -> sqlite3.Connection:
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


def file_hints(archive, chat: str, media_path: str) -> tuple[set[str], int | None]:
    """从同一份归档快照读取该会话路径的 MD5 集合和唯一已知大小。"""
    md5s, sizes = set(), set()
    with closing(_open(archive)) as conn:
        rows = conn.execute("SELECT raw FROM messages WHERE chat = ? AND media_kind = 'file' AND media_path = ?",
                            (chat, media_path))
        for (raw,) in rows:
            body = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
            meta = file_metadata(body)
            if meta["md5"] is not None:
                md5s.add(meta["md5"])
            if meta["size"] is not None:
                sizes.add(meta["size"])
    return md5s, sizes.pop() if len(sizes) == 1 else None


def file_md5s(archive, chat: str, media_path: str) -> set[str]:
    """按会话 username 和归档路径读取文件消息的内容 MD5。"""
    md5s, _ = file_hints(archive, chat, media_path)
    return md5s


def file_chat(archive, media_path: str) -> str | None:
    """为缺少会话的旧文件清单找唯一的来源会话。"""
    with closing(_open(archive)) as conn:
        rows = conn.execute("SELECT DISTINCT chat FROM messages WHERE media_kind = 'file' AND media_path = ? "
                            "AND chat <> '' LIMIT 2", (media_path,)).fetchall()
    if len(rows) > 1:
        raise ValueError("微信文件路径对应多个会话")
    return rows[0][0] if rows else None


def _like(s: str) -> str:
    return "%" + s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


_CHAT_SQL = """
SELECT m.chat AS username, COALESCE(c.display_name, m.chat) AS name,
       COALESCE(ch.kind, 'person') AS kind, m.n AS msg_count, m.last AS last_time,
       ch.unread_count AS unread_count, ch.summary AS summary
FROM (SELECT chat, count(*) n, max(create_time) last FROM messages GROUP BY chat) m
LEFT JOIN (SELECT username, kind, unread_count, summary FROM chats) ch
       ON ch.username = m.chat
LEFT JOIN contacts c ON c.username = m.chat
"""


def chats(archive) -> list[dict]:
    """有消息的会话，按最近消息时间倒序。"""
    conn = _open(archive)
    try:
        rows = conn.execute(_CHAT_SQL + " ORDER BY m.last DESC").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def resolve_chat(archive, chat: str) -> str:
    """username 或显示名 → username。"""
    conn = _open(archive)
    try:
        rows = [dict(r) for r in conn.execute(_CHAT_SQL)]
    finally:
        conn.close()
    exact = [r for r in rows if r["username"] == chat]
    if exact:
        return exact[0]["username"]
    exact = [r for r in rows if r["name"] == chat]
    if len(exact) == 1:
        return exact[0]["username"]
    if len(exact) > 1:
        raise AmbiguousChat(chat, exact)
    low = chat.lower()
    part = [r for r in rows if low in r["name"].lower() or low in r["username"].lower()]
    if len(part) == 1:
        return part[0]["username"]
    if part:
        raise AmbiguousChat(chat, part)
    raise ChatNotFound(chat)


_MSG_COLS = ("m.chat, m.local_id, m.server_id, m.create_time, m.local_type, m.base_type, m.sender, "
             "m.is_self, m.text, m.media_kind, m.media_name, m.media_path, "
             "COALESCE(c.display_name, m.sender) AS sender_name, "
             "COALESCE(cc.display_name, m.chat) AS chat_name")
_MSG_FROM = ("FROM messages m LEFT JOIN contacts c ON c.username = m.sender "
             "LEFT JOIN contacts cc ON cc.username = m.chat")


def messages(archive, chat: str, since: int | None = None, until: int | None = None,
             limit: int = 100, before_id: int | None = None) -> list[dict]:
    """某会话的消息，按时间正序返回「满足条件的最新 limit 条」。
    since 含、until 不含（Unix 秒）；before_id：只要 local_id 更小的（翻页用，传上一页最早一条的 local_id）。"""
    username = resolve_chat(archive, chat)
    where, args = ["m.chat = ?"], [username]
    if since is not None:
        where.append("m.create_time >= ?")
        args.append(int(since))
    if until is not None:
        where.append("m.create_time < ?")
        args.append(int(until))
    if before_id is not None:
        where.append("m.local_id < ?")
        args.append(int(before_id))
    conn = _open(archive)
    try:
        rows = conn.execute(
            f"SELECT {_MSG_COLS} {_MSG_FROM} WHERE {' AND '.join(where)} "
            "ORDER BY m.create_time DESC, m.local_id DESC LIMIT ?", (*args, int(limit))).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in reversed(rows)]


def message(archive, chat: str, local_id: int):
    """精确一条消息（会话 + local_id）；没有这条回 None。查会话名同样走 resolve_chat 的规则。"""
    username = resolve_chat(archive, chat)
    conn = _open(archive)
    try:
        rows = conn.execute(
            f"SELECT {_MSG_COLS} {_MSG_FROM} WHERE m.chat = ? AND m.local_id = ?",
            (username, int(local_id))).fetchall()
    finally:
        conn.close()
    return dict(rows[0]) if rows else None


def search(archive, q: str, chat: str | None = None, since: int | None = None,
           until: int | None = None, limit: int = 50) -> list[dict]:
    """在消息文本里找子串（不区分 ASCII 大小写），最新的在前。"""
    where, args = ["m.text LIKE ? ESCAPE '\\'"], [_like(q)]
    if chat:
        where.append("m.chat = ?")
        args.append(resolve_chat(archive, chat))
    if since is not None:
        where.append("m.create_time >= ?")
        args.append(int(since))
    if until is not None:
        where.append("m.create_time < ?")
        args.append(int(until))
    conn = _open(archive)
    try:
        rows = conn.execute(
            f"SELECT {_MSG_COLS} {_MSG_FROM} WHERE {' AND '.join(where)} "
            "ORDER BY m.create_time DESC, m.local_id DESC LIMIT ?", (*args, int(limit))).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


class ArchiveReader:
    def __init__(self, path):
        self.path = path

    def chats(self):
        return chats(self.path)

    def resolve_chat(self, chat):
        return resolve_chat(self.path, chat)

    def messages(self, chat, **kw):
        return messages(self.path, chat, **kw)

    def message(self, chat, local_id):
        return message(self.path, chat, local_id)

    def search(self, q, **kw):
        return search(self.path, q, **kw)
