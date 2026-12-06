"""pybase.wechat —— 个人微信聊天记录备份核心库（只处理用户自己的数据）

流程：拍快照（cp -c）→ 增量镜像成明文 SQLite → 追加进只增不减的归档 → 只读查询。
- `sqlcipher`：SQLCipher 4 解密（页、WAL 已提交帧）、`verify_key(db_path, key) -> bool`
- `mirror`：增量镜像，salt 变化报 salt_changed 不覆盖
- `archive`：归档（消息去重追加、会话/联系人/群成员最新覆盖、media 库原样搬新增行）
- `query`：`chats` / `messages` / `search`
- `picks`：账号级短序号清单（w1、w2… 引用会话 / 消息 / 文件，picks.sqlite）
- `dat`：识别并解密微信图片 .dat
- `sync(...)`：一轮完整流程；`find_accounts(...)`：列账号目录

需要 `pip install "pybase[wechat]"`（cryptography）。全程只读微信目录，绝不写入。
包 import 不连带 cryptography：子模块靠模块级 __getattr__ 延迟加载。
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
import time
from contextlib import ExitStack, contextmanager

_LAZY = {
    "verify_key": "sqlcipher", "decrypt_db": "sqlcipher", "decrypt_page": "sqlcipher",
    "PageCipher": "sqlcipher", "SqlcipherError": "sqlcipher",
    "mirror_db": "mirror", "Archive": "archive", "ZstdUnavailable": "archive",
    "chats": "query", "messages": "query", "message": "query", "search": "query", "resolve_chat": "query",
    "ArchiveReader": "query", "AmbiguousChat": "query", "ChatNotFound": "query",
    "capture": "keycapture", "compile_hook": "keycapture", "prepare_app": "keycapture",
    "launch": "keycapture", "wait_for_key": "keycapture", "KeyCaptureError": "keycapture",
    "StepResult": "keycapture",
    "save_key": "keychain", "load_key": "keychain", "delete_key": "keychain",
    "KeychainError": "keychain",
    "decrypt_dat": "dat",
}


def __getattr__(name: str):
    import importlib
    if name in _LAZY:
        return getattr(importlib.import_module("." + _LAZY[name], __name__), name)
    if name in ("sqlcipher", "mirror", "archive", "query", "keycapture", "keychain", "picks", "dat"):
        return importlib.import_module("." + name, __name__)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


DEFAULT_ROOT = "~/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files"

# 要镜像的库（相对 db_storage）：联系人、会话、消息分库、媒体分库。fts/朋友圈等不在一期范围
_DB_PATTERNS = ("contact/contact.db", "session/session.db")


def find_accounts(root=None) -> list[dict]:
    """列账号目录（含 db_storage 的子目录，all_users 除外）。root 缺省 macOS 微信 4.x 的默认位置。"""
    root = os.path.expanduser(os.fspath(root) if root else DEFAULT_ROOT)
    out = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return out
    for n in names:
        p = os.path.join(root, n)
        if n == "all_users" or not os.path.isdir(os.path.join(p, "db_storage")):
            continue
        out.append({"name": n, "path": p, "db_storage": os.path.join(p, "db_storage"),
                    "wxid": n.rsplit("_", 1)[0] if "_" in n else n})
    return out


def _account_root(account_dir) -> str:
    parent, name = os.path.split(os.path.abspath(account_dir))
    root = os.path.join(os.path.realpath(parent), name)
    if not name or os.path.islink(root):
        raise ValueError("微信账号目录无效")
    return root


def _validate_media_rel(rel: str):
    if not isinstance(rel, str) or not rel or "\0" in rel or ".." in rel.split(os.sep):
        raise ValueError("微信文件路径无效")


def _resolve_media_path(root: str, rel: str) -> str:
    _validate_media_rel(rel)
    path = os.path.realpath(os.path.join(root, rel))
    if not path.startswith(root + os.sep):
        raise ValueError("微信文件路径超出账号目录")
    if not os.path.isfile(path):
        raise ValueError("微信文件不存在或不是普通文件")
    return path


def resolve_media_path(account_dir, rel: str) -> str:
    """解析账号相对媒体路径，仅接受账号目录内的现有普通文件。"""
    return _resolve_media_path(_account_root(account_dir), rel)


@contextmanager
def _open_media_dir(root, parents):
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        fd = os.open(root, dir_flags)
        stack.callback(os.close, fd)
        for parent in parents:
            fd = os.open(parent, dir_flags, dir_fd=fd)
            stack.callback(os.close, fd)
        yield fd


@contextmanager
def _open_media_at(dir_fd, name):
    file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(file_fd).st_mode):
            raise ValueError("微信文件不是普通文件")
        with os.fdopen(file_fd, "rb", closefd=False) as f:
            yield f
    finally:
        os.close(file_fd)


def _check_media_root(root, original, path, exclude_root_dirs):
    if not path.startswith(root + os.sep):
        raise ValueError("微信文件路径超出账号目录")
    original_top = os.path.relpath(original, root).split(os.sep, 1)[0].casefold()
    resolved_top = os.path.relpath(path, root).split(os.sep, 1)[0].casefold()
    for excluded in exclude_root_dirs:
        target = os.path.realpath(os.path.join(root, excluded))
        if (excluded.casefold() in (original_top, resolved_top)
                or path == target or path.startswith(target + os.sep)):
            raise ValueError("微信文件位于排除的目录")


@contextmanager
def open_media_file(account_dir, rel: str, *, exclude_root_dirs=()):
    """按目录描述符打开媒体；可排除账号根目录下的子目录及其链接别名。"""
    root = _account_root(account_dir)
    path = _resolve_media_path(root, rel)
    _check_media_root(root, os.path.join(root, rel), path, exclude_root_dirs)
    *parents, name = os.path.relpath(path, root).split(os.sep)
    with _open_media_dir(root, parents) as fd, _open_media_at(fd, name) as file:
        yield file


_MEDIA_HASH_LIMIT = 200 << 20


def _media_md5(file):
    before = os.fstat(file.fileno())
    if before.st_size > _MEDIA_HASH_LIMIT:
        return None
    digest = hashlib.md5(usedforsecurity=False)
    remaining = before.st_size
    while remaining:
        chunk = file.read(min(1 << 20, remaining))
        if not chunk:
            return None
        digest.update(chunk)
        remaining -= len(chunk)
    after = os.fstat(file.fileno())
    if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_size, after.st_mtime_ns, after.st_ctime_ns):
        return None
    file.seek(0)
    return digest.hexdigest()


@contextmanager
def open_media_resolved(account_dir, rel: str, *, md5s=frozenset(), size=None, exclude_root_dirs=()):
    """安全打开原文件或同目录的微信改名文件，返回 (file, 实际文件名)。"""
    _validate_media_rel(rel)
    root = _account_root(account_dir)
    original_root = os.path.abspath(account_dir)
    if os.path.isabs(rel) and rel.startswith(original_root + os.sep):
        rel = os.path.relpath(rel, original_root)
    original = os.path.join(root, rel)
    exclude_root_dirs = tuple(exclude_root_dirs)
    _check_media_root(root, original, os.path.realpath(original), exclude_root_dirs)
    if not original.startswith(root + os.sep) or os.path.basename(original) in ("", "."):
        raise ValueError("微信文件路径无效")

    *parents, name = os.path.relpath(original, root).split(os.sep)
    stem, ext = os.path.splitext(name)
    variant = re.compile(re.escape(stem) + r"(?:\([0-9]+\))*" + re.escape(ext))
    with _open_media_dir(root, parents) as fd, ExitStack() as selected:
        with ExitStack() as exact:
            try:
                file = exact.enter_context(_open_media_at(fd, name))
                matched = not md5s or _media_md5(file) in md5s
            except (OSError, ValueError):
                matched = False
            if matched:
                yield file, name
                return

        match = None
        with os.scandir(fd) as entries:
            for entry in entries:
                candidate = entry.name
                if candidate == name:
                    continue
                if md5s:
                    if os.path.splitext(candidate)[1].casefold() != ext.casefold():
                        continue
                elif not variant.fullmatch(candidate):
                    continue
                with ExitStack() as opening:
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        path = os.path.join(root, *parents, candidate)
                        _check_media_root(root, path, path, exclude_root_dirs)
                        file = opening.enter_context(_open_media_at(fd, candidate))
                        digest = _media_md5(file) if md5s else None
                        if md5s and digest not in md5s:
                            continue
                        if not md5s and size is not None and os.fstat(file.fileno()).st_size != size:
                            continue
                    except (OSError, ValueError):
                        continue
                    if match is not None:
                        if md5s and digest == match[2]:
                            continue
                        raise ValueError("微信文件有多个匹配，无法确认")
                    selected.enter_context(opening.pop_all())
                    match = file, candidate, digest
        if match is None:
            raise ValueError("找不到匹配的微信文件")
        yield match[0], match[1]


def _discover(db_storage: str) -> list[str]:
    """db_storage 下要镜像的库，顺序：contact、session、message_N、media_N。"""
    import re
    rels = [r for r in _DB_PATTERNS if os.path.exists(os.path.join(db_storage, r))]
    for sub, pat in (("message", r"message_\d+\.db"), ("message", r"media_\d+\.db")):
        d = os.path.join(db_storage, sub)
        if os.path.isdir(d):
            rels += [f"{sub}/{f}" for f in sorted(os.listdir(d)) if re.fullmatch(pat, f)]
    return rels


def sync(account_dir, key: bytes, work_dir, progress=None, cancel=None, *, me: str | None = None,
         accept_new_salt: bool = False) -> dict:
    """一轮：快照 → 增量镜像 → 归档追加。逐库隔离，一个库出错不影响其它。

    progress(phase, done, total)：phase 为 "mirror" / "archive"。
    cancel：threading.Event，置位后在库与页的边界停下（已提交的部分保留）。
    me：自己的 username，缺省取账号目录名去掉末尾 _<hash>。
    accept_new_salt：调用方确认某库换钥/重建后才传 True，旧镜像改名保留。
    返回 {ok, cancelled, elapsed, new_messages, dbs{rel: {...}}, errors[], warnings[], archive, mirror_dir}。
    """
    from . import archive as arc
    from . import mirror as mir

    t0 = time.time()
    account_dir = os.fspath(account_dir)
    work_dir = os.fspath(work_dir)
    dbs_dir = os.path.join(account_dir, "db_storage")
    mdir = os.path.join(work_dir, "mirror")
    os.makedirs(mdir, mode=0o700, exist_ok=True)
    apath = os.path.join(work_dir, "archive.sqlite")
    name = os.path.basename(account_dir.rstrip("/\\"))
    me = me or (name.rsplit("_", 1)[0] if "_" in name else name)
    res = {"ok": True, "cancelled": False, "new_messages": 0, "dbs": {}, "errors": [], "warnings": [],
           "archive": apath, "mirror_dir": mdir}

    def prog(phase, done, total):
        if progress:
            progress(phase, done, total)

    rels = _discover(dbs_dir)
    if not rels:
        res["ok"] = False
        res["errors"].append(f"{dbs_dir} 下没找到可镜像的库")
    # 1) 镜像
    try:
        for i, rel in enumerate(rels):
            prog("mirror", i, len(rels))
            if cancel is not None and cancel.is_set():
                raise mir.Cancelled()
            r = mir.mirror_db(os.path.join(dbs_dir, rel), mdir, key, rel=rel,
                              snap_dir=os.path.join(work_dir, "snap"), cancel=cancel,
                              accept_new_salt=accept_new_salt)
            res["dbs"][rel] = r
            if os.path.isdir(os.path.join(dbs_dir, rel + ".factory")):
                r["factory_present"] = True
                res["warnings"].append(f"{rel}.factory 存在：微信可能把库换钥重加密过")
            if r["status"] != mir.OK:
                res["ok"] = False
                res["errors"].append(f"{rel}: {r['status']} {r.get('error') or ''}".strip())
        prog("mirror", len(rels), len(rels))

        # 2) 归档（先联系人/会话，让消息能解析会话名）
        todo = [r for r in rels if res["dbs"].get(r, {}).get("status") == mir.OK]
        with arc.Archive(apath) as a:
            a.set_meta("me", me)
            a.conn.commit()
            for i, rel in enumerate(todo):
                prog("archive", i, len(todo))
                if cancel is not None and cancel.is_set():
                    raise mir.Cancelled()
                r = res["dbs"][rel]
                if not a.needs_archive(rel, r.get("gen", 0), r.get("salt")):
                    r["archived"] = "up_to_date"
                    continue
                try:
                    path = r["path"]
                    base = os.path.basename(rel)
                    if base == "contact.db":
                        r.update(a.update_contacts(path, rel, r["salt"], r["gen"]))
                    elif base == "session.db":
                        r.update(a.update_sessions(path, rel, r["salt"], r["gen"]))
                    elif base.startswith("message_"):
                        r.update(a.append_messages(path, rel, r["salt"], r["gen"], me, cancel))
                        res["new_messages"] += r["new_messages"]
                        if r["dedup_skipped"]:
                            res["warnings"].append(
                                f"{rel}: {r['dedup_skipped']} 条与归档里同 (会话, local_id) 的消息被跳过")
                        if r["unresolved_chats"]:
                            res["warnings"].append(f"{rel}: {r['unresolved_chats']} 张分表对不上会话名")
                    else:
                        r.update(a.append_raw_tables(path, rel, r["salt"], r["gen"],
                                                     os.path.splitext(base)[0], cancel))
                        for e in r.get("errors", []):
                            res["warnings"].append(f"{rel}: {e}")
                    r["archived"] = "ok"
                except InterruptedError:
                    raise mir.Cancelled()
                except Exception as e:
                    r["archived"] = "error"
                    r["archive_error"] = f"{type(e).__name__}: {e}"
                    res["ok"] = False
                    res["errors"].append(f"{rel}: 归档失败 {r['archive_error']}")
            prog("archive", len(todo), len(todo))
    except mir.Cancelled:
        res["cancelled"] = True
    res["elapsed"] = round(time.time() - t0, 3)
    return res
