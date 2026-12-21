"""Compatibility with the pre-migration WebSubmit project archive layout."""

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from pybase.archive.versions import VersionError, open_version_store


def test_reopen_old_project_ledger_import_flat_backup_and_rebuild_index(tmp_path):
    archive_id = "20375d2e-15eb-4bc3-9978-7adc3952c8a9"
    file_id = "7caaf421-8d37-436d-808b-3df68e404652"
    version_id = "3da563e8-8698-452b-abb4-b0534b855fe8"
    event_id = "9ad36cc3-899e-4ad2-afc4-fa1e6e039fc8"
    stamp = "2024-12-05T14:52:00.000000+00:00"
    project = tmp_path / "2024" / "241205J1001 检测"
    report = project / "4-报告" / "检测报告.txt"
    report.parent.mkdir(parents=True)
    report.write_bytes(b"working report")
    other = project / "8-其他材料"
    history = other / "历史版本"
    snapshot = history / "文档" / file_id / "V001_0123abcd_检测报告.txt"
    snapshot.parent.mkdir(parents=True)
    snapshot.write_bytes(b"old report")
    flat = other / "检测报告_20241205-145200-2.txt"
    flat.write_bytes(b"old flat backup")
    report_rel = report.relative_to(project).as_posix()
    ledger = history / "档案台账.sqlite3"
    index = history / "档案索引.json"

    # Frozen v1 WebSubmit schema and rows. Seed them independently of VersionStore.
    with closing(sqlite3.connect(ledger)) as db, db:
        db.executescript("""
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE files (id TEXT PRIMARY KEY, path TEXT UNIQUE NOT NULL);
            CREATE TABLE versions (
                id TEXT PRIMARY KEY, file_id TEXT NOT NULL REFERENCES files(id),
                number INTEGER NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL,
                snapshot TEXT NOT NULL, created_at TEXT NOT NULL, source TEXT NOT NULL,
                metadata TEXT NOT NULL, state TEXT NOT NULL, UNIQUE(file_id,number));
            CREATE TABLE events (
                id TEXT PRIMARY KEY, source TEXT NOT NULL, created_at TEXT NOT NULL,
                path TEXT NOT NULL, status TEXT NOT NULL, message TEXT NOT NULL,
                version_id TEXT, expected TEXT);
            PRAGMA user_version=1;
        """)
        db.execute("INSERT INTO meta VALUES ('archive_id',?)", (archive_id,))
        db.execute("INSERT INTO files VALUES (?,?)", (file_id, report_rel))
        db.execute(
            "INSERT INTO events VALUES (?,?,?,?,?,?,?,?)",
            (event_id, "external", stamp, report_rel, "complete", "已留存文档版本", version_id, None),
        )
        db.execute(
            "INSERT INTO versions VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                version_id, file_id, 1, hashlib.sha256(b"old report").hexdigest(),
                len(b"old report"), snapshot.relative_to(project).as_posix(),
                stamp, "external", '{"source_path": "旧项目/报告.txt"}',
                "complete",
            ),
        )

    store = open_version_store(project, subdirs=["6-其他"])
    old = store.get_version(file_id, version_id)
    assert old["snapshot_path"] == str(snapshot)
    assert old["metadata"]["source_path"] == "旧项目/报告.txt"
    assert store.history == history
    assert not (project / "6-其他").exists()

    assert store.scan_documents() == []
    files = {row["path"]: row["id"] for row in store.list_files()}
    assert files[report_rel] == file_id
    legacy, = store.versions(files[flat.relative_to(project).as_posix()])
    assert legacy["source"] == "legacy"
    assert legacy["metadata"]["association"] == "unknown"
    assert Path(legacy["snapshot_path"]).read_bytes() == flat.read_bytes()
    working, created = store.capture(report, return_created=True)
    assert not created
    assert working["number"] == 2
    assert re.fullmatch(r"V002_[0-9a-f]{8}_检测报告.txt", Path(working["snapshot_path"]).name)
    assert working["metadata"]["content_diff"]["summary"]

    exported = json.loads(index.read_text(encoding="utf-8"))
    assert exported["schema_version"] == 1
    assert exported["archive_id"] == archive_id
    assert any(event["id"] == event_id for event in exported["events"])
    assert "snapshot_path" not in exported["versions"][0]

    ledger.unlink()
    reopened = open_version_store(project)
    assert reopened.history == history
    assert reopened.get_version(file_id, version_id) == old
    assert reopened.get_version(legacy["file_id"], legacy["id"]) == legacy
    reopened.restore(file_id, version_id)
    assert report.read_bytes() == b"old report"
    assert reopened.current_version_id(report) == version_id
    assert flat.read_bytes() == b"old flat backup"


def test_project_root_link_requires_host_approval_and_children_remain_protected(tmp_path):
    project = tmp_path / "real_project"
    project.mkdir()
    project_link = tmp_path / "registered"
    project_link.symlink_to(project, target_is_directory=True)
    with pytest.raises(VersionError):
        open_version_store(project_link)

    store = open_version_store(
        project_link, allow_project_link=lambda path: path == str(project_link),
        default_category="7-其他",
    )
    assert store.history == project_link / "7-其他" / "历史版本"
    sensitive = tmp_path / "outside.txt"
    sensitive.write_bytes(b"outside")
    child = project_link / "child.txt"
    child.symlink_to(sensitive)
    with pytest.raises(VersionError, match="符号链接"):
        store.capture(child)


# ---- 新建落盘：最后一次比对之后、落盘之前目标位置冒出文件
def _race_into(monkeypatch, target, intruder, *names):
    """在 `names` 这些 os 落盘调用真正动手前，往 `target` 写进别人的字节（只写一次）。"""
    import pybase.archive.versions as v

    for name in names:
        real = getattr(v.os, name)

        def racing(src, dst, *a, _real=real, **k):
            if Path(dst) == target and not target.exists():
                target.write_bytes(intruder)
            return _real(src, dst, *a, **k)
        monkeypatch.setattr(v.os, name, racing)


def _new_file_world(tmp_path):
    project = tmp_path / "proj"
    (project / "docs").mkdir(parents=True)
    store = open_version_store(project)
    staged = tmp_path / "staged.txt"
    staged.write_bytes(b"rendered bytes")
    return store, project / "docs" / "new.txt", staged


def _landing_leftovers(folder):
    return [p.name for p in folder.iterdir() if p.name.startswith(".version-land-")]


@pytest.mark.parametrize("expected", ["", None])
def test_new_file_landing_never_overwrites_a_file_created_after_the_check(tmp_path, monkeypatch, expected):
    from pybase.archive.versions import VersionConflict

    store, target, staged = _new_file_world(tmp_path)
    intruder = b"someone else's bytes"
    _race_into(monkeypatch, target, intruder, "link", "replace")
    with pytest.raises(VersionConflict):
        store.replace(target, staged, source="export", expected_sha256=expected)
    assert target.read_bytes() == intruder                       # 外来字节一个不动
    assert _landing_leftovers(target.parent) == []
    event = store.events()[0]
    assert event["status"] == "aborted" and event["path"] == "docs/new.txt"   # 这次的准备收了尾，不挂着待核对


def test_new_file_landing_falls_back_to_exclusive_create_without_hard_links(tmp_path, monkeypatch):
    import errno

    import pybase.archive.versions as v
    from pybase.archive.versions import VersionConflict

    def no_links(src, dst):
        raise OSError(errno.EPERM, "hard links not supported here")
    monkeypatch.setattr(v.os, "link", no_links)

    store, target, staged = _new_file_world(tmp_path)
    got = store.replace(target, staged, source="export", expected_sha256="")
    assert got["changed"] is True and target.read_bytes() == b"rendered bytes"
    assert _landing_leftovers(target.parent) == []

    # 退路上同样不覆盖：独占创建撞上已有文件就按冲突停
    other = target.with_name("other.txt")
    intruder = b"created meanwhile"
    real_open = v.os.open

    def racing_open(path, flags, *a, **k):
        if Path(path) == other and not other.exists():
            other.write_bytes(intruder)
        return real_open(path, flags, *a, **k)
    monkeypatch.setattr(v.os, "open", racing_open)
    with pytest.raises(VersionConflict):
        store.replace(other, staged, source="export", expected_sha256="")
    assert other.read_bytes() == intruder and _landing_leftovers(target.parent) == []


def _swap_during_copy(monkeypatch, target, intruder, *, fail):
    """不支持硬链接时的退路上：往正位拷内容时（拷一半或拷完），别处用 rename 把正位换成自己的文件（0644），
    `fail` 时随后模拟磁盘满。"""
    import errno
    import os
    import shutil

    import pybase.archive.versions as v

    monkeypatch.setattr(v.os, "link", lambda src, dst: (_ for _ in ()).throw(OSError(errno.EPERM, "no hard links")))
    real_copy = shutil.copyfileobj
    outside = target.parent.parent.parent / "outside.bin"

    def copying(fsrc, fdst, *a, **k):
        if not os.path.basename(str(getattr(fsrc, "name", ""))).startswith(".version-land-"):
            return real_copy(fsrc, fdst, *a, **k)
        if fail:
            fdst.write(fsrc.read(3))
        else:
            real_copy(fsrc, fdst, *a, **k)
        if intruder is not None:
            outside.write_bytes(intruder)
            outside.chmod(0o644)
            os.replace(outside, target)
        if fail:
            raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(shutil, "copyfileobj", copying)


def _after_reopen(target):
    """重开台账（打开时 `_recover` 收拾 prepared 事件）后：这次事件的状态、这份文件完成的版本数。"""
    store = open_version_store(target.parent.parent)
    files = {f["path"]: f for f in store.list_files()}
    return store.events()[0]["status"], files["docs/new.txt"]["version_count"]


@pytest.mark.parametrize("intruder", [b"swapped in by someone else", b"rendered bytes"], ids=["other-bytes", "same-bytes"])
@pytest.mark.parametrize("fail", [True, False], ids=["disk-full", "copy-finished"])
def test_exclusive_create_fallback_never_touches_a_swapped_in_file(tmp_path, monkeypatch, fail, intruder):
    """换进来的就算与待写内容一字不差（same-bytes）也不是这次写的：不算成功，重开台账也不转成 complete。"""
    import stat

    from pybase.archive.versions import VersionConflict

    store, target, staged = _new_file_world(tmp_path)
    _swap_during_copy(monkeypatch, target, intruder, fail=fail)
    with pytest.raises(VersionError, match="写入未完整确认") as got:
        store.replace(target, staged, source="export", expected_sha256="")
    assert not isinstance(got.value, VersionConflict)
    assert target.read_bytes() == intruder                                   # 外来字节不删、不改
    assert stat.S_IMODE(target.stat().st_mode) == 0o644                     # 权限也不动（不按路径设权限）
    assert store.events()[0]["status"] == "conflict"                         # 不计成功、明确待核对
    assert _landing_leftovers(target.parent) == []
    assert _after_reopen(target) == ("conflict", 0)


def test_exclusive_create_fallback_keeps_the_scene_on_failure(tmp_path, monkeypatch):
    """写一半出错：已建出的目标不按路径删（删的那一刻它可能已被换成别人的），留现场报写入未确认。"""
    store, target, staged = _new_file_world(tmp_path)
    _swap_during_copy(monkeypatch, target, None, fail=True)
    with pytest.raises(VersionError, match="写入未完整确认"):
        store.replace(target, staged, source="export", expected_sha256="")
    assert target.read_bytes() == b"ren" and _landing_leftovers(target.parent) == []   # 现场在，临时件清了
    assert store.events()[0]["status"] == "conflict" and _after_reopen(target) == ("conflict", 0)


def test_exclusive_create_fallback_never_deletes_the_target_by_path(tmp_path, monkeypatch):
    """出错之后、按路径删目标之前那一刻别处换进文件：退路根本不按路径删目标，换进来的照样在。"""
    import os

    import pybase.archive.versions as v

    store, target, staged = _new_file_world(tmp_path)
    _swap_during_copy(monkeypatch, target, None, fail=True)
    intruder, outside, tried = b"swapped in just before the delete", tmp_path / "late.bin", []
    for name in ("unlink", "remove"):
        real = getattr(v.os, name)

        def deleting(p, *a, _real=real, **k):
            if Path(p) == target:
                tried.append(p)
                outside.write_bytes(intruder)
                os.replace(outside, target)
            return _real(p, *a, **k)
        monkeypatch.setattr(v.os, name, deleting)
    with pytest.raises(VersionError, match="写入未完整确认"):
        store.replace(target, staged, source="export", expected_sha256="")
    assert tried == [] and target.read_bytes() == b"ren"
    assert _after_reopen(target) == ("conflict", 0)


@pytest.mark.parametrize("case", ["same-bytes-swapped", "empty-content"])
def test_exclusive_create_fallback_identity_read_failure_still_closes_and_marks_conflict(tmp_path, monkeypatch, case):
    """独占创建之后取身份（fstat）就报 EIO：描述符照样关掉，这次的版本与事件记成 conflict，
    重开台账也不按内容判成 complete——(a) 正位已换成同样字节的别的文件；(b) 待写内容为空，不换件也同字节。"""
    import errno
    import os

    import pybase.archive.versions as v

    store, target, staged = _new_file_world(tmp_path)
    if case == "empty-content":
        staged.write_bytes(b"")
    monkeypatch.setattr(v.os, "link", lambda src, dst: (_ for _ in ()).throw(OSError(errno.EPERM, "no hard links")))
    real_open, real_fstat, mine = v.os.open, v.os.fstat, {}
    outside = tmp_path / "outside.bin"

    def opening(p, flags, *a, **k):
        fd = real_open(p, flags, *a, **k)
        if Path(p) == target and flags & os.O_EXCL:
            st = real_fstat(fd)
            mine.update(fd=fd, id=(st.st_dev, st.st_ino))
            if case == "same-bytes-swapped":
                outside.write_bytes(staged.read_bytes())
                os.replace(outside, target)
        return fd

    def fstat(fd):
        if fd == mine.get("fd") and not mine.get("failed"):
            mine["failed"] = True
            raise OSError(errno.EIO, "Input/output error")
        return real_fstat(fd)
    monkeypatch.setattr(v.os, "open", opening)
    monkeypatch.setattr(v.os, "fstat", fstat)
    with pytest.raises(VersionError, match="写入未完整确认"):
        store.replace(target, staged, source="export", expected_sha256="")
    assert mine.get("failed")

    def still_open():
        try:
            st = real_fstat(mine["fd"])
        except OSError:
            return False
        return (st.st_dev, st.st_ino) == mine["id"]          # 号被别的文件复用了不算没关
    assert not still_open()                                    # 描述符已关
    assert target.read_bytes() == staged.read_bytes() and _landing_leftovers(target.parent) == []
    assert _after_reopen(target) == ("conflict", 0)
    reopened = open_version_store(target.parent.parent)
    with reopened._locked() as db:
        states = [r[0] for r in db.execute("SELECT state FROM versions")]
    assert states and set(states) == {"conflict"}             # 版本也是 conflict，不是 complete


def test_new_file_and_overwrite_still_land(tmp_path):
    store, target, staged = _new_file_world(tmp_path)
    got = store.replace(target, staged, source="export", expected_sha256="")
    assert got["changed"] is True and target.read_bytes() == b"rendered bytes"
    assert target.stat().st_nlink == 1 and _landing_leftovers(target.parent) == []   # 不留第二个名字
    staged.write_bytes(b"second render")
    current = hashlib.sha256(target.read_bytes()).hexdigest()
    got = store.replace(target, staged, source="export", expected_sha256=current)
    assert got["changed"] is True and target.read_bytes() == b"second render"
    assert got["previous_version"] and Path(got["previous_version"]["snapshot_path"]).read_bytes() == b"rendered bytes"
