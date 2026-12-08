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
