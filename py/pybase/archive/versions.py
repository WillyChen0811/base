"""Portable, immutable document versions and recoverable local replacements.

The project-local SQLite ledger is authoritative; its JSON export travels with
snapshots and permits rebuilding a missing ledger. Working paths are relative so
moving a complete project does not change file identities. No hard links
(new files are landed exclusively via a transient link whose temporary name is removed at once).

不变量：所有版本（含正位上那一版）都在库里，正位文件只是选中那一版的一份拷贝，
所以覆盖永远不会丢东西（覆盖前 `ensure_stored()`/`_capture_locked()` 一句即可）。
"当前是哪一版"不设指针，现场哈希判定，`current_version_id()`/`current_version()`
是唯一出口。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .document_diff import compare_documents
from .paths import HISTORY_DIR, is_history_path, is_legacy_backup_path

HISTORY_NAME = HISTORY_DIR
DEFAULT_CATEGORY = "6-其他"
INDEX_NAME = "档案索引.json"
DB_NAME = "档案台账.sqlite3"
DOCUMENT_EXTENSIONS = frozenset({
    ".docx", ".doc", ".pdf", ".xlsx", ".xls", ".pptx", ".ppt", ".odt",
    ".rtf", ".txt", ".md", ".csv", ".png", ".jpg", ".jpeg", ".tif", ".tiff",
})
_LOCKS = {}
_LOCKS_GUARD = threading.Lock()


def is_document(path) -> bool:
    """这份文件归不归版本库管。判据只有扩展名，只此一处。

    **不是文档的一律不留快照**，最要紧的是录屏：`2-视频` 下动辄几个 G，
    留一份快照就等于把项目目录翻倍，而录屏本来也不会被人改来改去、没有
    "上一版"可言。jtl、zip、安装包同理。真要保一份旧的，用户自己拷一份
    就是了——这件事不值得程序拿磁盘去换。

    闸设在原语上而不是每个调用方那里：`is_document` 这条规矩原先由扫描、
    取回、界面各抄一遍，于是传档那个新调用方一加进来就漏了（录屏传上去
    本地立刻多一份等大的快照）。调用方仍可以先问一句（决定给不给按钮），
    但那是界面的事，不再是唯一的闸。
    """
    return os.path.splitext(str(path))[1].lower() in DOCUMENT_EXTENSIONS

# 版本库占用提醒阈值，**只有这一个绝对数**：要回答的问题只有"占了很多磁盘吗"。
# 不做自动瘦身——docx 本身就是压过的图片，再压一遍只省 0.5%。
# 这个数是拍的，等真实项目的占用数据出来再调。
ARCHIVE_USAGE_ALERT_BYTES = 500 * 1024 * 1024


def _format_size(n):
    """按量级走的人类可读大小（B/KB/MB/GB/TB），供 `usage()` 的提醒文案用——
    固定写死 MB 的话，一个几十 KB 的项目会显示成"约 0MB"，比没有单位还误导。
    """
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.0f}{unit}" if unit == "B" else f"{size:.1f}{unit}"
        size /= 1024
    return f"{size:.1f}TB"


class VersionError(RuntimeError):
    pass


class VersionConflict(VersionError):
    pass


def _sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _stamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _readable_dir(p, allow_project_link):
    # 读不了（无权限等 OSError）当不是目录，跳过
    try:
        return p.is_dir() and (not p.is_symlink() or bool(allow_project_link and allow_project_link(str(p))))
    except OSError:
        return False


def _readable_file(p):
    # 读不了（无权限等 OSError）当没有这个文件
    try:
        return p.is_file()
    except OSError:
        return False


def find_project_root(path, *, allow_project_link=None, is_project_layout=None):
    p = Path(os.path.abspath(path))
    if p.is_file() or p.suffix:
        p = p.parent
    layouts = []
    for parent in (p, *p.parents):
        try:
            names = [x.name for x in parent.iterdir() if _readable_dir(x, allow_project_link)]
        except OSError:
            continue
        if any(_readable_file(parent / n / HISTORY_NAME / DB_NAME) or
               _readable_file(parent / n / HISTORY_NAME / INDEX_NAME) for n in names):
            return str(parent)
        if is_project_layout is not None and is_project_layout(names):
            layouts.append(parent)
    # A real ledger always wins over nested folders that happen to have numbers.
    return str(layouts[0]) if layouts else None


def is_managed(path, *, allow_project_link=None, is_project_layout=None):
    if Path(path).suffix.lower() not in DOCUMENT_EXTENSIONS:
        return False
    folder = find_project_root(path, allow_project_link=allow_project_link, is_project_layout=is_project_layout)
    if not folder:
        return False
    # Do not create an archive merely because a cleanup preview asks about it.
    candidates = list(Path(folder).glob(f"*/{HISTORY_NAME}/{DB_NAME}"))
    if not candidates:
        return False
    try:
        return open_version_store(folder, allow_project_link=allow_project_link).contains(path)
    except Exception as exc:
        raise VersionError(f"无法确认文档保护状态，已停止清理：{exc}") from exc


class _LandUnconfirmed(VersionError):
    """独占创建的退路上，`path` 已经建出来之后出的事：正位上的是不是这次写的、写全没有，说不准。
    `replace()` 把这次的版本与事件记成 conflict（不留 prepared 让下次打开按内容判），报写入未确认。"""


def _same_file(mine, path):
    """`path` 现在是不是 `mine`（自己那个文件描述符 fstat 的结果）指的那个文件：按 dev/ino 认，不按名字认。"""
    try:
        now = os.lstat(path)
    except OSError:
        return False
    return (now.st_dev, now.st_ino) == (mine.st_dev, mine.st_ino)


def _land_exclusive(tmp, path):
    """把写好的 `tmp` 落到原本空着的 `path`；`path` 已存在就抛 FileExistsError，什么都不改。

    先用硬链接：要么整份出现、要么不动，成功后删掉临时名（不留第二个名字）。所在文件系统
    不支持硬链接时退回独占创建再拷内容（`_copy_exclusive`）。"""
    try:
        os.link(tmp, path)
    except FileExistsError:
        raise
    except OSError:
        _copy_exclusive(tmp, path)
    os.unlink(tmp)


def _copy_exclusive(tmp, path):
    """独占创建（O_EXCL）`path`，经同一个文件描述符拷内容、设权限，**之后不再按路径动它**。

    建好之后别处随时可能把 `path` 换成别的文件，按路径删或改就可能落到别人的文件上：
    所以写一半出错**不删**正位，留现场报写入未确认（临时件 `tmp` 由调用方清）；写完再按身份
    （dev/ino）核对一次，已经不是自己建的那份也报写入未确认，不算写成。"""
    mode = stat.S_IMODE(os.stat(tmp).st_mode)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as out, open(tmp, "rb") as src:
            # 身份在拷之前、描述符交给 with 之后取：取失败也照样关描述符、按写入未确认收尾
            mine = os.fstat(out.fileno())
            shutil.copyfileobj(src, out)
            out.flush()
            if hasattr(os, "fchmod"):
                os.fchmod(out.fileno(), mode)
            os.fsync(out.fileno())
    except Exception as exc:
        raise _LandUnconfirmed(f"写入中途出错（{exc}），已建出的目标文件没有删，留现场待核对") from exc
    if not _same_file(mine, path):
        raise _LandUnconfirmed("目标位置在写入期间被换成了别的文件，没有动它")


class VersionStore:
    def __init__(
        self, project_folder, subdirs=None, *,
        allow_project_link: Callable[[str], bool] | None = None,
        default_category: str = DEFAULT_CATEGORY,
    ):
        self.root = Path(os.path.abspath(project_folder))
        # The host can allow a link at the project root. _safe still checks its children.
        if not self.root.is_dir() or (
            self.root.is_symlink() and not (allow_project_link and allow_project_link(str(self.root)))
        ):
            raise VersionError("项目目录不存在或是符号链接")
        existing = []
        for p in self.root.iterdir():
            history = p / HISTORY_NAME
            if p.is_dir() and ((history / DB_NAME).exists() or (history / INDEX_NAME).exists()):
                existing.append(history)
        if len(existing) > 1:
            raise VersionError("项目存在多个历史台账，请先核对目录")
        other = next((s for s in (subdirs or []) if "其他" in s), default_category)
        if Path(other).name != other or other in (".", ".."):
            raise VersionError("历史目录配置无效")
        self.history = existing[0] if existing else self.root / other / HISTORY_NAME
        self._safe(self.history, allow_history=True)
        self.history.mkdir(parents=True, exist_ok=True)
        self.db_path = self.history / DB_NAME
        self._safe(self.db_path, allow_history=True)
        self._safe(self.history / INDEX_NAME, allow_history=True)
        self._safe(self.history / ".lock", allow_history=True)
        with _LOCKS_GUARD:
            self.lock = _LOCKS.setdefault(str(self.root), threading.RLock())
        with self._locked() as db:
            self._initialize(db)
            self._recover(db)

    def _digest(self, path):
        return _sha(path)

    def _safe(self, path, allow_history=False):
        p = Path(os.path.abspath(path if os.path.isabs(path) else self.root / path))
        try:
            rel = p.relative_to(self.root)
        except ValueError as exc:
            raise VersionError("文件必须位于本项目目录内") from exc
        if not rel.parts:
            raise VersionError("不能将项目根目录作为文件")
        probe = self.root
        for part in rel.parts:
            probe = probe / part
            if probe.is_symlink():
                raise VersionError("不通过符号链接操作档案")
        if not allow_history and is_history_path(str(p)):
            raise VersionError("历史版本只能查看或通过恢复功能使用")
        return p

    @contextmanager
    def _locked(self):
        with self.lock:
            # OS lock serializes workers and independent RPC processes. It is
            # automatically released after a crash, unlike a lock directory.
            with open(self.history / ".lock", "a+b") as lockfile:
                if os.name == "nt":
                    import msvcrt
                    lockfile.seek(0)
                    lockfile.write(b"0")
                    lockfile.flush()
                    lockfile.seek(0)
                    msvcrt.locking(lockfile.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lockfile, fcntl.LOCK_EX)
                db = sqlite3.connect(self.db_path, timeout=30)
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                try:
                    yield db
                finally:
                    db.close()
                    if os.name == "nt":
                        lockfile.seek(0)
                        msvcrt.locking(lockfile.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(lockfile, fcntl.LOCK_UN)

    def _initialize(self, db):
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > 1:
            raise VersionError("档案台账来自更新的程序，请升级后打开")
        if version:
            return
        db.executescript("""
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE files (id TEXT PRIMARY KEY, path TEXT UNIQUE NOT NULL);
            CREATE TABLE versions (
                id TEXT PRIMARY KEY, file_id TEXT NOT NULL REFERENCES files(id),
                number INTEGER NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL,
                snapshot TEXT NOT NULL, created_at TEXT NOT NULL, source TEXT NOT NULL,
                metadata TEXT NOT NULL, state TEXT NOT NULL,
                UNIQUE(file_id,number));
            CREATE TABLE events (
                id TEXT PRIMARY KEY, source TEXT NOT NULL, created_at TEXT NOT NULL,
                path TEXT NOT NULL, status TEXT NOT NULL, message TEXT NOT NULL,
                version_id TEXT, expected TEXT);
        """)
        index = self.history / INDEX_NAME
        if index.exists():
            try:
                payload = json.loads(index.read_text(encoding="utf-8"))
                if payload.get("schema_version") != 1:
                    raise VersionError("不支持的档案索引版本")
                for row in payload["files"]:
                    self._safe(row["path"], allow_history=is_legacy_backup_path(self.root / row["path"]))
                    db.execute("INSERT INTO files VALUES (?,?)", (row["id"], row["path"]))
                for row in payload["versions"]:
                    snapshot = self._safe(row["snapshot"], allow_history=True)
                    if not snapshot.is_relative_to(self.history) or self._digest(snapshot) != row["sha256"]:
                        raise VersionError("历史快照缺失或摘要不符，无法重建台账")
                    db.execute("INSERT INTO versions VALUES (?,?,?,?,?,?,?,?,?,?)", tuple(row[k] for k in
                               ("id", "file_id", "number", "sha256", "size", "snapshot", "created_at", "source", "metadata", "state")))
                for row in payload["events"]:
                    db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?)", tuple(row[k] for k in
                               ("id", "source", "created_at", "path", "status", "message", "version_id", "expected")))
                archive_id = payload["archive_id"]
                for key, value in payload.get("metadata", {}).items():
                    if key != "archive_id":
                        db.execute("INSERT INTO meta VALUES (?,?)", (key, value))
            except Exception:
                db.rollback()
                # DDL persists; reset schema so the next open retries the index,
                # rather than silently treating a partial import as a new archive.
                db.executescript("DROP TABLE events; DROP TABLE versions; DROP TABLE files; DROP TABLE meta;")
                raise
        else:
            archive_id = str(uuid.uuid4())
        db.execute("INSERT INTO meta VALUES ('archive_id',?)", (archive_id,))
        db.execute("PRAGMA user_version=1")
        db.commit()
        self._export(db)

    def _export(self, db):
        data = {"schema_version": 1, "archive_id": db.execute("SELECT value FROM meta WHERE key='archive_id'").fetchone()[0]}
        # `export_pending` 是内部记账（见 `_flush`），不是档案元数据，不进导出——
        # 它自己的生命周期只在 sqlite 里，索引 JSON 不该带一份它的快照
        data["metadata"] = {r["key"]: r["value"] for r in db.execute("SELECT * FROM meta")
                            if r["key"] != "export_pending"}
        for table in ("files", "versions", "events"):
            data[table] = [dict(r) for r in db.execute(f"SELECT * FROM {table}")]
        fd, tmp = tempfile.mkstemp(prefix=".index-", dir=self.history)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.history / INDEX_NAME)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _export_pending(self, db):
        row = db.execute("SELECT value FROM meta WHERE key='export_pending'").fetchone()
        return bool(row) and row["value"] == "1"

    def _flush(self, db, changed):
        """提交这次的改动，并把索引 JSON 补齐到与 sqlite 一致——**只在需要时**。

        `changed` 是这次调用自己知道的改动。但只看它不够：`_export` 本身可能
        失败（磁盘满、权限、网络盘掉线），失败发生在 sqlite 已经 commit 之后，
        于是台账里的数据已经变了、索引 JSON 却没跟上；如果下一次调用恰好
        `changed` 为 False（内容没有再变），"只有变了才导出"就会让索引永远
        停在旧的那份——这正是那份索引的价值所在（台账损坏时的恢复依据），
        漏写比多写危险得多。

        所以欠一次导出这件事**要跨调用持久记住**，记在 `meta` 表的
        `export_pending`：`changed` 为真时先把它置 1，**与这次的数据写入
        同一个事务提交**（这里统一在这一次 `commit()` 里）——不能先导出再
        标脏，也不能先清标记再导出，两种顺序都会在"进程恰好在两步之间被杀"
        时留下同一个洞。导出成功之后才把标记清掉；导出失败就原样留着，
        下一次任何操作（哪怕这次内容根本没变）都会看见它、重新尝试导出。

        稳态（没有改动、也没有欠账）时这里一次 `_export` 都不跑——扫描几百
        份没有变化的文档仍然是 O(n)，不会因为加了这道保险退化。
        """
        if changed:
            db.execute("INSERT INTO meta(key,value) VALUES ('export_pending','1') "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
        db.commit()
        if not (changed or self._export_pending(db)):
            return
        self._export(db)
        db.execute("DELETE FROM meta WHERE key='export_pending'")
        db.commit()

    def _recover(self, db):
        """收拾"上次写到一半没收尾"的那些 prepared 事件——正常情况下**没有活要干**。

        `capture()`/`replace()`/`list_files()`/`versions()` 每次打开台账都会
        调它，而一次崩溃中断只会留下极少数 prepared 事件（通常是 0）。先用一条
        `SELECT` 判有没有活，没有就直接返回——不进循环、不 commit、不
        `_export`。原先无条件跑到底再 commit+export：一次扫描几百个文档时，
        这几百次"什么都没干"的 export 全部重写一遍整份索引 JSON，是扫描
        O(n²) 的主要来源（哈希本身只占实测耗时的 2%）。
        """
        prepared = db.execute("SELECT * FROM events WHERE status='prepared'").fetchall()
        if not prepared:
            return
        for event in prepared:
            target = self._safe(event["path"])
            version = db.execute("SELECT * FROM versions WHERE id=?", (event["version_id"],)).fetchone()
            digest = self._digest(target) if target.is_file() else ""
            if digest == version["sha256"]:
                db.execute("UPDATE versions SET state='complete' WHERE id=?", (version["id"],))
                status, message = "complete", "启动核对确认文件写入已完成"
            elif digest == event["expected"]:
                status, message = "aborted", "写入未完成，原件保留"
                db.execute("UPDATE versions SET state='aborted' WHERE id=?", (version["id"],))
            else:
                status, message = "conflict", "中断后工作文件已改变，保留全部快照待核对"
                db.execute("UPDATE versions SET state='conflict' WHERE id=?", (version["id"],))
            db.execute("UPDATE events SET status=?,message=? WHERE id=?", (status, message, event["id"]))
        self._flush(db, True)

    def _file(self, db, path):
        rel = path.relative_to(self.root).as_posix()
        row = db.execute("SELECT * FROM files WHERE path=?", (rel,)).fetchone()
        if row is None:
            row = {"id": str(uuid.uuid4()), "path": rel}
            db.execute("INSERT INTO files VALUES (?,?)", (row["id"], rel))
        return row

    def _version_dict(self, row):
        if row is None:
            return None
        result = dict(row)
        result["snapshot_path"] = str(self._safe(result["snapshot"], allow_history=True))
        result["metadata"] = json.loads(result["metadata"])
        return result

    def _latest(self, db, file_id):
        return db.execute("SELECT * FROM versions WHERE file_id=? AND state='complete' ORDER BY number DESC LIMIT 1", (file_id,)).fetchone()

    def _current_row(self, db, file_id, abs_path):
        """正位这份文件现在对应哪一条版本行（持锁内用）。找不到返回 None。

        先拿"入库那一刻记下的大小+mtime"对一次，对上就不必哈希（那份文件
        自那以后没被动过）；对不上一律哈希。快路只是省一次读盘，判据始终
        是内容本身。
        """
        if not abs_path.is_file():
            return None
        rows = db.execute(
            "SELECT * FROM versions WHERE file_id=? AND state='complete' ORDER BY number DESC",
            (file_id,)).fetchall()
        st = abs_path.stat()
        for row in rows:
            meta = json.loads(row["metadata"])
            if (meta.get("local_size") == st.st_size
                    and meta.get("local_mtime_ns") == st.st_mtime_ns):
                return row
        digest = self._digest(abs_path)
        for row in rows:
            if row["sha256"] == digest:
                return row
        return None

    def _find_by_digest(self, db, file_id, digest):
        """这个文件的历史版本里有没有一样的内容——按内容找，不是只跟最新一版比。

        版本身份因此变成"这份内容有没有在这个文件的历史里出现过"：文件被
        改回某个旧内容时（比如用户在 Word 里撤销了一路改动，或者外部工具
        把文件还原成了上周那份），不该因为它不等于"最新一版"就又存一份
        重复快照。只认 `state='complete'` 的版本——pending/aborted/conflict
        要么还没落地要么已经作废，都不能算数。
        """
        return db.execute(
            "SELECT * FROM versions WHERE file_id=? AND state='complete' AND sha256=? ORDER BY number DESC LIMIT 1",
            (file_id, digest)).fetchone()

    def _next_number(self, db, file_id):
        return db.execute("SELECT coalesce(max(number),0)+1 FROM versions WHERE file_id=?", (file_id,)).fetchone()[0]

    def _snapshot_dir(self, file_id):
        target_dir = self.history / "文档" / file_id
        self._safe(target_dir, allow_history=True).mkdir(parents=True, exist_ok=True)
        return target_dir

    def _insert_version_row(self, db, file, digest, size, snapshot, source, metadata, state, latest):
        number = self._next_number(db, file["id"])
        detail = dict(metadata or {})
        if latest is not None and Path(file["path"]).suffix.lower() in {".docx", ".txt", ".md", ".csv"}:
            detail["content_diff"] = compare_documents(self.root / latest["snapshot"], snapshot)
        row = (str(uuid.uuid4()), file["id"], number, digest, size,
               snapshot.relative_to(self.root).as_posix(), _stamp(), source,
               json.dumps(detail, ensure_ascii=False), state)
        db.execute("INSERT INTO versions VALUES (?,?,?,?,?,?,?,?,?,?)", row)
        return db.execute("SELECT * FROM versions WHERE id=?", (row[0],)).fetchone()

    def _snapshot(self, db, file, source_path, source, metadata=None, state="complete", force=False):
        """返回 `(version_row, created)`。

        `created=False` 表示这份内容已经在这个文件的历史版本里存在，原样
        把那一版返回，没有插入任何新行——调用方据此判断值不值得触发一次
        `_flush`/事件记录，不能再靠"是不是最新一版"这种旧判据（见
        `_find_by_digest`）。`force=True` 时永远新建一条（`restore()`/
        `checkout()` 需要"这次操作重新用了这份旧内容"这件事本身留痕，
        不是"内容其实一直没变过"）。
        """
        st = source_path.stat()
        digest = self._digest(source_path)
        if not force:
            existing = self._find_by_digest(db, file["id"], digest)
            if existing is not None:
                return existing, False
        latest = self._latest(db, file["id"])
        number = self._next_number(db, file["id"])
        target_dir = self._snapshot_dir(file["id"])
        snapshot = target_dir / f"V{number:03d}_{uuid.uuid4().hex[:8]}_{Path(file['path']).name}"
        with open(source_path, "rb") as src, open(snapshot, "xb") as dst:
            shutil.copyfileobj(src, dst, 4 * 1024 * 1024)
            dst.flush()
            os.fsync(dst.fileno())
        after = source_path.stat()
        if self._digest(snapshot) != digest or (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns, after.st_ino):
            snapshot.unlink()
            raise VersionConflict("文件正在变化，请保存并关闭文档后重试")
        # 记下"这一版入库时，正位那份文件的大小与 mtime"。**它只是免哈希的
        # 快路，不是状态**：`current_version_id` 拿它对得上就跳过哈希，对不上
        # 一律老老实实哈希。存量台账没这两个键，自然退回哈希，不用迁移。
        detail = dict(metadata or {})
        # **这一版的内容是从哪儿来的**，首次入库时写死一个绝对路径。看路径就
        # 知道这份档案的来历（本地正位、在办、存档、补充上传……），不必再
        # 拿大小+时间去猜"这是不是上次从那台服务器取回的那一份"。
        detail.setdefault("source_path", str(source_path))
        detail.setdefault("local_size", after.st_size)
        detail.setdefault("local_mtime_ns", after.st_mtime_ns)
        row = self._insert_version_row(db, file, digest, snapshot.stat().st_size, snapshot, source, detail, state, latest)
        return row, True

    def _capture_locked(self, db, file, path, source, metadata=None):
        """在已经持有 db 连接/锁的调用里确保这份内容已经入库。

        `capture()`、`ensure_stored()` 的公开入口，以及 `replace()` 的基准
        捕获（先把正位现在这份存住再覆盖），最终都走这一段——不各写一份。
        返回 `(version_row, created)`；`created=False` 时没有插入任何新行，
        调用方不该因此触发一次 `_flush`/事件记录。
        """
        row, created = self._snapshot(db, file, path, source, metadata)
        if created:
            db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?)",
                       (str(uuid.uuid4()), source, _stamp(), file["path"], "complete", "已留存文档版本", row["id"], None))
        return row, created

    def capture(self, path, source="external", metadata=None, _legacy=False, *, return_created=False):
        """Capture a working file. With return_created, return (version, created)."""
        path = self._safe(path, allow_history=_legacy and is_legacy_backup_path(path))
        if not path.is_file():
            raise VersionError("文档不存在")
        if not is_document(path):
            raise VersionError(f"这类文件不做版本快照：{path.name}")
        with self._locked() as db:
            self._recover(db)
            file = self._file(db, path)
            row, created = self._capture_locked(db, file, path, source, metadata)
            # 只有插了新版本才值得重写整份索引。这是本地一律哈希之后的热
            # 路径：一次扫描几百份文档、几百份内容都没变，原先无条件
            # export 会把 O(n) 的扫描拖成 O(n²)（json.dump 整份
            # files+versions+events）。`_flush` 还会补上"上次导出失败、这次
            # 内容虽没变也要重试"那条自愈路径。
            self._flush(db, created)
            version = self._version_dict(row)
            return (version, created) if return_created else version

    def ensure_stored(self, path, source="external", metadata=None):
        """确保正位这份文件的内容已经在库里，没有就存成一版。幂等。

        返回这份内容对应的版本；文件不存在时返回 None（没什么要保的）。
        与 `capture()` 是同一段逻辑——`capture()` 对不存在的文件报错，是因为
        它的调用方（扫描、显式记录一次改动）明确知道那里应该有个文件；
        这里的调用方（`checkout()` 动手前的自保、`replace()` 的基准捕获）
        只是想"顺手把现在这份存住"，文件恰好不存在时没什么要保的，不该
        算错误。
        """
        p = Path(os.path.abspath(path if os.path.isabs(path) else self.root / path))
        if not p.is_file() or not is_document(p):
            return None
        return self.capture(p, source=source, metadata=metadata)

    def store_bytes(self, path, data, source="save", metadata=None, *, return_created=False):
        """把一段内容入库成这个路径的一个版本，但**不碰正位文件**。

        取回要用它：从服务器下载的内容先入库，换不换到正位是另一个动作、
        由用户点 `checkout()` 决定。内容已经是这个文件的已知版本时不重复
        存，返回那一版（与 `capture()`/`ensure_stored()` 同一条判据，见
        `_find_by_digest`）。`path` 只作身份标识，不要求它已存在。
        `return_created=True` 时返回 `(version, created)`。
        """
        path = self._safe(path)
        if not is_document(path):
            raise VersionError(f"这类文件不做版本快照：{path.name}")
        # 来源绝对路径：取回入库时就是服务器上那个路径（调用方放在
        # `metadata["remote_path"]` 里），看一眼就知道这一版是从哪台、
        # 哪个目录取回来的
        metadata = dict(metadata or {})
        metadata.setdefault("source_path", metadata.get("remote_path") or str(path))
        digest = hashlib.sha256(data).hexdigest()
        with self._locked() as db:
            self._recover(db)
            file = self._file(db, path)
            existing = self._find_by_digest(db, file["id"], digest)
            if existing is not None:
                self._flush(db, False)
                version = self._version_dict(existing)
                return (version, False) if return_created else version
            latest = self._latest(db, file["id"])
            target_dir = self._snapshot_dir(file["id"])
            number = self._next_number(db, file["id"])
            snapshot = target_dir / f"V{number:03d}_{uuid.uuid4().hex[:8]}_{Path(file['path']).name}"
            fd, tmp = tempfile.mkstemp(prefix=".version-write-", dir=target_dir)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, snapshot)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            row = self._insert_version_row(db, file, digest, snapshot.stat().st_size, snapshot, source, metadata, "complete", latest)
            db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?)",
                       (str(uuid.uuid4()), source, _stamp(), file["path"], "complete", "已留存文档版本（未落地）", row["id"], None))
            self._flush(db, True)
            version = self._version_dict(row)
            return (version, True) if return_created else version

    def checkout(self, path, version_id):
        """把库里某一版拷到正位。**这个内容早就在库里了，不新建版本、不
        新建快照**——这是版本身份那条规矩(`_find_by_digest`)对 checkout
        同样成立的地方：来回切换同一份文件的两个旧版本，台账与磁盘占用
        都不应该跟着切换次数往上涨。

        步骤只有两步：
        1. 确保正位现在这份内容已经入库（`_capture_locked`，与
           `ensure_stored()` 同一段逻辑，只是在同一把锁/同一个 db 连接里
           执行，避免对同一份 sqlite 文件嵌套加锁/嵌套事务）——这一步保证
           **永远不会丢东西**，不需要任何"先备份、失败再挪回来"的补救；
        2. 把目标版本已有的快照文件**原样拷到正位**。完事，不经过
           `replace()`（`replace()` 是"写入一份新内容"的入口，new 内容永远
           另开版本号是它的正确语义；checkout 换的是"正位摆哪一版"，两件
           事不一样）。

        内容与目标版本已经一致时什么都不做（幂等），返回 `changed: False`。
        返回值形状与 `replace()` 一致：`{"path","changed","version",
        "previous_version"}`，`version` 就是 `version_id` 对应的那一版
        （因为没有新建，它自己就是结果）。
        """
        path = self._safe(path)
        with self._locked() as db:
            self._recover(db)
            version = db.execute("SELECT * FROM versions WHERE id=? AND state='complete'", (version_id,)).fetchone()
            if version is None:
                raise VersionError("找不到该版本")
            file = db.execute("SELECT * FROM files WHERE id=?", (version["file_id"],)).fetchone()
            if file is None or file["path"] != path.relative_to(self.root).as_posix():
                raise VersionError("版本与目标路径不匹配")
            snapshot = self._safe(version["snapshot"], allow_history=True)
            if not snapshot.is_file() or self._digest(snapshot) != version["sha256"]:
                raise VersionError("历史快照缺失或已被修改，已停止操作")
            current = self._digest(path) if path.is_file() else ""
            result_version = self._version_dict(version)
            if current == version["sha256"]:
                return {"path": str(path), "changed": False, "version": result_version, "previous_version": result_version}
            if current:
                prev_row, prev_created = self._capture_locked(db, file, path, "external")
                self._flush(db, prev_created)
                previous_version = self._version_dict(prev_row)
            else:
                previous_version = None
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".version-checkout-", suffix=path.suffix, dir=path.parent)
            os.close(fd)
            try:
                shutil.copyfile(snapshot, tmp)
                with open(tmp, "rb") as f:
                    os.fsync(f.fileno())
                if path.exists():
                    shutil.copymode(path, tmp)
                if (self._digest(path) if path.is_file() else "") != current:
                    raise VersionConflict("原文件在操作期间已改变，已停止操作")
                self._safe(path)
                os.replace(tmp, path)
            except Exception as exc:
                raise VersionError(f"切换版本未完成，正位保留原样：{exc}") from exc
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            return {"path": str(path), "changed": True, "version": result_version, "previous_version": previous_version}

    def record_sent(self, version_id, target, origin="upload", when=None):
        """记下这一版**什么时候传到了哪里**（传档/归档的目标路径）。

        进来的方向（谁写的、什么时候、source/metadata）`capture`/`replace`
        早就记了；出去的方向原先没有任何记录，而"这一版送到过哪儿"是人查
        历史时要看的。**它不参与"归没归档"的判断**——那句话只能跟服务器
        现比得出，见 `archive.locations.stage`。

        存在 `events` 表里（随台账一起进 `_export` 的索引 JSON，不另起
        一张表）：`status='sent'`，`expected` 字段复用来存目标（与它在
        aborted/conflict 事件里存"期望的 sha256"是同一个字段、不同语义，
        因为都只是"这条事件的第二个身份维度"）。

        幂等：同一版传到同一目标重复记录只更新时间戳，不产生第二行——
        调用方要的是"传过没有"，不是"传了几次"。同一版可以记多个不同的
        目标（先传到在办、再传到存档），互不覆盖。
        """
        with self._locked() as db:
            self._recover(db)
            version = db.execute("SELECT * FROM versions WHERE id=? AND state='complete'", (version_id,)).fetchone()
            if version is None:
                raise VersionError("找不到该版本")
            file = db.execute("SELECT * FROM files WHERE id=?", (version["file_id"],)).fetchone()
            stamp = when or _stamp()
            existing = db.execute(
                "SELECT id FROM events WHERE version_id=? AND status='sent' AND expected=?",
                (version_id, target)).fetchone()
            if existing is not None:
                # 同一版传到同一目标：更新时间，来源也跟着更新——真传上去过
                # （upload）之后再被人点一次确认，事实仍然是"传过"，反过来
                # 人先点过、后来真传了，也该升级成事实
                db.execute("UPDATE events SET created_at=?, message=? WHERE id=?",
                           (stamp, origin, existing["id"]))
            else:
                db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?)",
                           (str(uuid.uuid4()), "sent", stamp, file["path"] if file else "",
                            "sent", origin, version_id, target))
            self._flush(db, True)
            return self._version_dict(version)

    def sent_targets(self, version_id):
        """这一版都被 `record_sent` 记过传到哪些目标。

        返回 `[{"target": ..., "sent_at": ..., "origin": ...}, ...]`，按时间排列。

        **这是日志，不是判据。** "这个项目归没归档"只能拿本地正位文件跟服务器
        现比得出——传上去的东西会被别人覆盖、改动、移走，本地记得自己发过一次
        什么也说明不了。这里留着是为了"历史可查"：这一版什么时候送到过哪儿，
        人要查的时候有据可依。

        **`origin` 区分这一笔是事实还是人的判断**：`upload` = 传档真的把它传上去
        了；`confirmed` = 人在界面上点了确认。要拿它当证据时只认 `upload`——
        客户画像那边学过同一条：只存事实行、人工判断另存，混进去就再也分不开。
        """
        with self._locked() as db:
            rows = db.execute(
                "SELECT expected AS target, created_at AS sent_at, message AS origin FROM events "
                "WHERE version_id=? AND status='sent' ORDER BY created_at",
                (version_id,)).fetchall()
            return [dict(r) for r in rows]

    def write_bytes(self, path, data, source="save", expected_sha256=None, metadata=None):
        path = self._safe(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".version-write-", suffix=path.suffix, dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            return self.replace(path, tmp, source, expected_sha256, metadata)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def replace(self, path, staged_path, source="save", expected_sha256=None, metadata=None, _force=False):
        """用 `staged_path` 的内容覆盖正位。**动手前先 `ensure_stored()`
        （`_capture_locked`）**，所以覆盖不会丢东西，不需要"先挪旧件、失败
        再挪回来"的补救。写入分两步：落一条 pending 版本 → 原子换文件成功
        才转 complete；中断时下次打开由 `_recover()` 收尾。
        """
        path = self._safe(path)
        staged = Path(staged_path)
        if not staged.is_file() or staged.is_symlink() or staged.resolve() == path.resolve():
            raise VersionError("新文件必须是独立的临时副本")
        with self._locked() as db:
            self._recover(db)
            current = self._digest(path) if path.is_file() else ""
            if expected_sha256 is not None and expected_sha256 != current:
                raise VersionConflict("原文件在操作期间已改变，已停止覆盖")
            file = self._file(db, path)
            if current:
                previous, baseline_changed = self._capture_locked(db, file, path, "external")
            else:
                previous, baseline_changed = None, False
            self._flush(db, baseline_changed)  # baseline must survive even if new rendering fails
            if previous is not None and self._digest(staged) == current and not _force:
                return {"path": str(path), "changed": False, "version": self._version_dict(previous), "previous_version": self._version_dict(previous)}
            new, _created = self._snapshot(db, file, staged, source, metadata, "pending", force=True)
            event_id = str(uuid.uuid4())
            db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?)", (event_id, source, _stamp(), file["path"], "prepared", "等待写入确认", new["id"], current))
            self._flush(db, True)
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".version-land-", suffix=path.suffix, dir=path.parent)
            os.close(fd)
            try:
                shutil.copyfile(self.root / new["snapshot"], tmp)
                with open(tmp, "rb") as f:
                    os.fsync(f.fileno())
                if path.exists():
                    shutil.copymode(path, tmp)
                if (self._digest(path) if path.is_file() else "") != current:
                    raise VersionConflict("原文件在操作期间已改变，已停止覆盖")
                self._safe(path)
                if current:
                    os.replace(tmp, path)
                else:
                    # 正位原本是空的（新建）：比对之后才出现的文件不是要覆盖的那份。
                    # 用"目标已存在就失败"的方式落盘，撞上了按冲突停，不碰别人的字节
                    try:
                        _land_exclusive(tmp, path)
                    except FileExistsError:
                        raise VersionConflict("目标位置在操作期间出现了文件，已停止写入") from None
                db.execute("UPDATE versions SET state='complete' WHERE id=?", (new["id"],))
                db.execute("UPDATE events SET status='complete',message='已写入并留存版本' WHERE id=?", (event_id,))
                self._flush(db, True)
            except VersionConflict:
                # 落盘之前就停了，正位没动：这次准备的版本作废、事件收尾（收尾失败也照样报冲突，
                # 下次打开 `_recover()` 会按现场字节核对）
                try:
                    db.execute("UPDATE versions SET state='aborted' WHERE id=?", (new["id"],))
                    db.execute("UPDATE events SET status='aborted',message='写入前目标已改变，未写入' WHERE id=?",
                               (event_id,))
                    self._flush(db, True)
                except Exception:  # noqa: BLE001
                    pass
                raise
            except _LandUnconfirmed as exc:
                # 正位上的不一定是这次写的（可能是别处换进来的同样字节）：明确记成 conflict，
                # 不留 prepared——下次打开按内容核对会把它判成 complete
                try:
                    db.execute("UPDATE versions SET state='conflict' WHERE id=?", (new["id"],))
                    db.execute("UPDATE events SET status='conflict',message=? WHERE id=?",
                               (f"写入未确认，保留现场待核对：{exc}", event_id))
                    self._flush(db, True)
                except Exception:  # noqa: BLE001
                    pass
                raise VersionError(f"写入未完整确认，旧版已保留；请刷新核对：{exc}") from exc
            except Exception as exc:
                # Prepared state is durable. The next open reconciles actual
                # bytes; never roll back over an external writer's new content.
                raise VersionError(f"写入未完整确认，旧版已保留；请刷新核对：{exc}") from exc
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            return {"path": str(path), "changed": True, "version": self._version_dict(new), "previous_version": self._version_dict(previous)}

    def contains(self, path):
        rel = self._safe(path).relative_to(self.root).as_posix()
        with self._locked() as db:
            return db.execute("SELECT 1 FROM files WHERE path=?", (rel,)).fetchone() is not None

    def list_files(self):
        with self._locked() as db:
            self._recover(db)
            result = []
            for row in db.execute("SELECT * FROM files ORDER BY path"):
                latest = self._latest(db, row["id"])
                metadata = json.loads(latest['metadata']) if latest else {}
                # "当前是哪一版"= 正位那份文件对应的那一版，不是版本号最大的
                # 那一版（还原到旧版之后两者就不是一回事了）。正位那份内容
                # 不在库里（人改完还没扫描）时给 0，与"一版都没有"同档——
                # 界面上显示 "—"，不假装知道。
                current = self._current_row(db, row["id"], self._safe(row["path"], allow_history=True))
                result.append({**dict(row), "name": Path(row["path"]).name,
                    "current_version": current["number"] if current else 0,
                    "version_count": db.execute("SELECT count(*) FROM versions WHERE file_id=? AND state='complete'", (row["id"],)).fetchone()[0],
                    "legacy": is_history_path(self.root / row["path"]),
                    "data_revision_sha256": metadata.get('data_revision_sha256'),
                    "report_serial": metadata.get('report_serial'),
                    "missing": not self._safe(row["path"], allow_history=True).is_file()})
            return result

    def events(self):
        with self._locked() as db:
            return [dict(r) for r in db.execute("SELECT * FROM events ORDER BY created_at DESC LIMIT 500")]

    def versions(self, file_id):
        with self._locked() as db:
            self._recover(db)
            return [self._version_dict(r) for r in db.execute("SELECT * FROM versions WHERE file_id=? AND state='complete' ORDER BY number DESC", (file_id,))]

    def get_version(self, file_id, version_id):
        with self._locked() as db:
            row = db.execute("SELECT * FROM versions WHERE file_id=? AND id=? AND state='complete'", (file_id, version_id)).fetchone()
            if row is None:
                raise VersionError("找不到该文件的版本")
            result = self._version_dict(row)
            snapshot = Path(result["snapshot_path"])
            if not snapshot.is_file() or self._digest(snapshot) != row["sha256"]:
                raise VersionError("历史快照缺失或已被修改，已停止操作")
            return result

    def restore(self, file_id, version_id):
        """把某一版放回正位——与 `checkout()` 是同一个动作（按 file_id 定位
        路径这层是它独有的入口）,不再另起一套版本创建逻辑：内容早就在
        `version_id` 那一版里了，不该因为"这是一次还原"就多存一份。

        **还原是一个动作，不是一份新内容**：动作进事件表（这里记一条
        "已还原到版本 N"），内容进版本表——这条分工对整套都成立。原先靠
        `metadata.restored_from` 挂在一个新建的版本上，是旧模型（"身份看
        最新一版"）的产物，随身份规则一起收掉。

        对外返回形状不变（`checkout()` 的返回本来就与 `replace()` 同形状），
        调用方不用跟着改。
        """
        with self._locked() as db:
            file = db.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
            if file is None:
                raise VersionError("文件不存在")
            target = self._safe(file["path"])
        result = self.checkout(target, version_id)
        with self._locked() as db:
            self._recover(db)
            version = db.execute("SELECT * FROM versions WHERE id=?", (version_id,)).fetchone()
            db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?)",
                       (str(uuid.uuid4()), "restore", _stamp(), file["path"], "complete",
                        f"已还原到版本 {version['number']}", version_id, None))
            self._flush(db, True)
        return result

    def current_version_id(self, path):
        """正位这份文件现在对应库里哪一版——按内容哈希比对，不设指针（见
        模块顶部的不变量）。返回 `version_id`；正位文件不存在、或者内容
        不在这个文件的历史版本里，都返回 `None`。

        给界面用来标出"这一版正摆在正位上"（`delete_version()` 会拒绝删
        它），不必真删一次才知道会被拒。文件不在台账里也返回 `None`。
        """
        p = self._safe(path, allow_history=True)
        if not p.is_file():
            return None
        with self._locked() as db:
            rel = p.relative_to(self.root).as_posix()
            file = db.execute("SELECT * FROM files WHERE path=?", (rel,)).fetchone()
            if file is None:
                return None
            row = self._current_row(db, file["id"], p)
            return row["id"] if row else None

    def current_version(self, path):
        """正位这份文件现在对应的那一版（完整字典），没有就 None。

        与 `current_version_id()` 是同一段逻辑的两个出口——要看这一版的
        metadata（比如它是从哪个远端路径取回来的）时用这个，免得调用方
        拿到 id 再回头翻一遍所有版本。
        """
        p = self._safe(path, allow_history=True)
        if not p.is_file():
            return None
        with self._locked() as db:
            rel = p.relative_to(self.root).as_posix()
            file = db.execute("SELECT * FROM files WHERE path=?", (rel,)).fetchone()
            if file is None:
                return None
            return self._version_dict(self._current_row(db, file["id"], p))

    def delete_version(self, version_id):
        """删掉库里的一版：版本行 + 它的快照文件，并在 `events` 里记一条
        "删了哪一版"——**删除是动作，进事件**，与 `restore()` 同规矩。

        **硬约束：不许删正位那份对应的那一版。** 这是"覆盖永远不丢东西"
        这条不变量的地基——正位那份内容只要还留在库里，任何一次覆盖动手
        前都能先把它存住；删掉它对应的版本，等于让"正位现在这份"变成一份
        没有备份的孤本，下一次覆盖就是真的丢东西，`supersede` 那类"先挪
        旧件、失败再挪回来"的补救机制正因为有这条不变量才能退场。判据
        是哈希一下正位文件（本地免费）：对得上就拒绝，错误信息说清楚
        "要删，先把正位切到别的版本"。**正位文件已经不存在时不拦**——
        那份文件本身都没了，谈不上"删了这一版就丢了正位的备份"。

        只能删 `state='complete'` 的版本：`versions()` 本来就只把这些列
        给用户挑，pending/aborted/conflict 是内部记账用的中间状态，不该
        出现在"可以删"的清单里。
        """
        with self._locked() as db:
            self._recover(db)
            version = db.execute("SELECT * FROM versions WHERE id=? AND state='complete'", (version_id,)).fetchone()
            if version is None:
                raise VersionError("找不到该版本，或它不是可删除的已完成版本")
            file = db.execute("SELECT * FROM files WHERE id=?", (version["file_id"],)).fetchone()
            if file is not None:
                target = self._safe(file["path"], allow_history=True)
                if target.is_file() and self._digest(target) == version["sha256"]:
                    raise VersionError("这是正位上那份文件现在的内容，删了它这份文件就没有备份了；要删请先把正位切换到别的版本（checkout）再删")
            snapshot = self._safe(version["snapshot"], allow_history=True)
            db.execute("DELETE FROM versions WHERE id=?", (version_id,))
            db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?)",
                       (str(uuid.uuid4()), "delete", _stamp(), file["path"] if file else "", "complete",
                        f"已删除版本 {version['number']}", version_id, None))
            # 先提交台账再删物理文件：进程如果恰好在这中间被杀，宁可留下
            # 一份没人引用的孤儿快照（白占一点空间，将来可以再收拾），也
            # 不要反过来在台账里留一条指向不存在快照的幽灵版本（get_version
            # 一读就会报"历史快照缺失"）。
            self._flush(db, True)
        if snapshot.is_file():
            snapshot.unlink()

    def usage(self, *, alert_bytes=None):
        """版本库占用统计：整体大小、按文件分组（供界面列"最大的几份是
        谁"）、版本总数，外加一条"该归档了"的提醒。

        **不做任何自动清理**：这是档案不是缓存，版本数量再多也不代表该
        淘汰哪一份（perf 那边"最近 30 份副本"的上限是另一件事，那是可以
        重新生成的调试产物，不能照搬到不可再生的历史存档上）。删不删、
        什么时候删完全是用户的事，`delete_version()` 只给手动删除的口子。

        大小按 `versions.size` 这个入库时就记下来的列直接求和，不重新
        stat 快照文件——一次 usage() 因此是一条 SQL 聚合查询，不是一次
        文件系统遍历。`total_size`/`version_count`/`by_file` 统计**所有
        状态**的版本行（pending/aborted/conflict 的快照文件同样占着真实
        磁盘空间，诚实报出来；只有"可以删"那件事才只看 complete，见
        `delete_version()`）。
        """
        with self._locked() as db:
            self._recover(db)
            rows = db.execute(
                "SELECT files.id AS file_id, files.path AS path, "
                "count(*) AS version_count, coalesce(sum(versions.size),0) AS total_size "
                "FROM files JOIN versions ON versions.file_id = files.id "
                "GROUP BY files.id").fetchall()
            by_file = [{"file_id": r["file_id"], "path": r["path"], "name": Path(r["path"]).name,
                        "version_count": r["version_count"], "total_size": r["total_size"]} for r in rows]
            working_total = 0
            for row in db.execute("SELECT path FROM files"):
                p = self._safe(row["path"], allow_history=True)
                if p.is_file():
                    working_total += p.stat().st_size
        by_file.sort(key=lambda r: r["total_size"], reverse=True)
        total_size = sum(r["total_size"] for r in by_file)
        version_count = sum(r["version_count"] for r in by_file)
        if alert_bytes is None:
            alert_bytes = ARCHIVE_USAGE_ALERT_BYTES
        alert = total_size > alert_bytes
        message = (
            f"版本库已占用约 {_format_size(total_size)}（{version_count} 个版本），"
            "建议尽快归档：归档之后本地这份材料可以走「传档清理」删掉，版本库会跟着释放。"
        ) if alert else None
        return {
            "total_size": total_size,
            "version_count": version_count,
            "working_total_size": working_total,
            "by_file": by_file,
            "alert": alert,
            "message": message,
        }

    def relocate(self, old_path, new_path):
        old = self._safe(old_path).relative_to(self.root).as_posix()
        new = self._safe(new_path).relative_to(self.root).as_posix()
        with self._locked() as db:
            updates = [(new + row["path"][len(old):], row["id"]) for row in db.execute("SELECT * FROM files")
                       if row["path"] == old or row["path"].startswith(old + "/")]
            for path, file_id in updates:
                db.execute("UPDATE files SET path=? WHERE id=?", (path, file_id))
            if updates:
                db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?)", (str(uuid.uuid4()), "rename", _stamp(), new, "complete", f"原路径：{old}", None, None))
            # 即使这次没有要改名的行，也顺手补一次上次欠下的导出——`_flush`
            # 自己会判断有没有活要干，不改也不会因此白跑一次 export
            self._flush(db, bool(updates))

    def scan_documents(self, background=False):
        """走一遍项目目录，把没留过版本的文档收进台账。

        **本地一律对文档算哈希**，直接交给 `capture()`（`_snapshot` 本来就会
        拿这份哈希与台账里最新一条 sha256 比：一样就什么都不做，`capture()`
        本身是幂等的）。判据是内容本身，不是大小/mtime 这类旁证。

        这条与传档复核（`file_verifications`）、`file_inventory` 的清单刻意
        走的不是一条路：那两处判据是"大小 + 秒级 mtime"，是因为对象在**远端**
        ——要重算就得先把文件拉下来，代价真实存在。本地文档统统是几十份、
        几百 MB 量级，全量哈希是毫秒到几百毫秒的事，早先"重算太慢"的顾虑不
        成立，套用远端那条判据反而会带来一类新 bug：任何"大小/mtime 之外的
        判据被刷新动作意外改变"的场景（这份项目文件清单本来就是给"两个位置
        比对文件"用的，它的刷新与"这份内容有没有留过档"压根是两件事）都会让
        版本扫描误判成"没变"，漏掉真实的内容变化。所以这里不接任何外部清单，
        也不必自己维护一份基准——`capture()` 的幂等判断就是唯一判据。
        """
        import time
        errors = []

        def on_error(exc: OSError) -> None:
            """目录读不动要报出来，`os.walk` 默认静悄悄吞掉——不进去也不报错，
            调用方会以为"这次全扫过了、没出错"，那底下没留过档的文档就再也
            没有机会被发现。"""
            name = getattr(exc, "filename", "") or ""
            try:
                rel = str(Path(name).relative_to(self.root))
            except ValueError:
                rel = name or "."
            errors.append({"path": rel.replace(os.sep, "/"), "message": str(exc)})

        for root, dirs, names in os.walk(self.root, onerror=on_error):
            dirs[:] = [n for n in dirs if not n.startswith((".", "~")) and not is_history_path(os.path.join(root, n)) and not Path(root, n).is_symlink()]
            for name in names:
                path = Path(root, name)
                if name.startswith((".", "~")) or path.suffix.lower() not in DOCUMENT_EXTENSIONS:
                    continue
                try:
                    st = path.stat()
                    if background and time.time() - st.st_mtime < 30:
                        continue
                    if is_legacy_backup_path(path):
                        self.capture(path, "legacy", {"association": "unknown"}, _legacy=True)
                    elif not is_history_path(path):
                        self.capture(path, "external")
                except Exception as exc:
                    errors.append({"path": str(path.relative_to(self.root)), "message": str(exc)})
        return errors


def open_version_store(
    project_dir, *, subdirs=(), allow_project_link=None, default_category=DEFAULT_CATEGORY,
) -> VersionStore:
    """Open or initialize the project-local archive."""
    return VersionStore(
        project_dir, subdirs, allow_project_link=allow_project_link, default_category=default_category,
    )
