import os
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from pybase.archive.backup import OverwriteEntry, prepare_backup, preserve_before_overwrite
from pybase.archive.inventory import Inventory, InventoryEntry, InventorySource
from pybase.archive.transfer import (
    ExpectedVersion, UploadCheckpoint, UploadPlan, UploadTarget, apply_upload,
)
from pybase.archive.versions import VersionError, open_version_store


def digest(data):
    return sha256(data).hexdigest()


class FakeSMB:
    def __init__(self):
        self.target = "在办/P001 项目"
        self.dirs = {self.target}
        self.files = {}
        self.calls = []
        self.failure = set()
        self.unknown = set()
        self.on_upload = None
        self.create_won = True
        self.listing = []

    def list_dir(self, path):
        self.calls.append(("list", path))
        return self.listing

    def mkdir_exclusive(self, path):
        self.calls.append(("create", path))
        if self.create_won:
            self.dirs.add(path)
        return self.create_won

    def exists(self, path):
        if path in self.unknown:
            return None
        return path in self.dirs or path in self.files

    def download_file(self, path):
        self.calls.append(("read", path))
        return self.files[path]

    def upload_to_project(self, source, remote, *, project_root, replace_existing, **kwargs):
        assert self.exists(project_root)
        if not replace_existing and remote in self.files:
            return {"success": False, "conflict": True}
        return self._upload(source, remote, kwargs)

    def upload_if_unchanged(self, source, remote, *, project_root, expected_sha256, **kwargs):
        assert self.exists(project_root)
        if digest(self.files[remote]) != expected_sha256:
            return {"success": False, "conflict": True}
        return self._upload(source, remote, kwargs)

    def _upload(self, source, remote, kwargs):
        self.calls.append(("upload", remote))
        if self.on_upload:
            self.on_upload(source, remote, kwargs)
        if remote in self.failure:
            return {"success": False, "message": "连接中断"}
        data = Path(source).read_bytes()
        self.files[remote] = data
        return {"success": True, "size": len(data)}


@pytest.fixture
def project(tmp_path):
    folder = tmp_path / "P001 项目"
    folder.mkdir()
    return folder


def test_backup_stays_in_project_and_only_reads_selected_target_documents(project):
    (project / "local.docx").write_bytes(b"local")
    (project / "new.docx").write_bytes(b"new")
    (project / "~temp.docx").write_bytes(b"temp")
    (project.parent / "other.docx").write_bytes(b"other")
    store = open_version_store(project)
    smb = FakeSMB()
    smb.files.update({f"{smb.target}/new.docx": b"old", f"{smb.target}/only.docx": b"only"})
    inventory = Inventory(InventorySource("target", smb.target, "working"),
                          (InventoryEntry("new.docx", 3, ""), InventoryEntry("video.mp4", 9, "")))
    first = prepare_backup(project, inventory, store=store, smb=smb, draft_id="draft")
    assert first.state == "ready"
    assert {(item.source_id, item.rel_path, item.outcome) for item in first.items} == {
        ("local", "local.docx", "created"), ("local", "new.docx", "created"),
        ("target", "new.docx", "created"), ("target", "video.mp4", "out_of_scope"),
    }
    assert smb.calls == [("read", f"{smb.target}/new.docx")]
    again = prepare_backup(project, inventory, store=store, smb=smb, draft_id="draft")
    assert {item.outcome for item in again.items} == {"reused", "out_of_scope"}
    vault = replace(inventory, source=InventorySource("vault", "存档/P001", "vault"))
    smb.calls.clear()
    result = prepare_backup(project, vault, store=store, smb=smb, draft_id="draft")
    assert result.state == "ready"
    assert not smb.calls
    assert (project / "new.docx").read_bytes() == b"new"


def test_backup_reports_remote_failure_and_reuses_local_backup(project):
    (project / "report.docx").write_bytes(b"local")
    store = open_version_store(project)
    smb = FakeSMB()
    inventory = Inventory(InventorySource("target", smb.target, "working"),
                          (InventoryEntry("report.docx", 3, ""),))
    first = prepare_backup(project, inventory, store=store, smb=smb, draft_id="draft")
    assert first.state == "failed"
    assert first.items[-1].outcome == "failed"
    smb.files[f"{smb.target}/report.docx"] = b"old"
    again = prepare_backup(project, inventory, store=store, smb=smb, draft_id="draft")
    assert [item.outcome for item in again.items] == ["reused", "created"]


def test_preserve_rejects_unknown_existence_and_version_store_failure(project):
    smb = FakeSMB()
    entry = OverwriteEntry(str(project / "report.docx"), f"{smb.target}/report.docx")
    smb.unknown.add(entry.remote_path)
    with pytest.raises(VersionError, match="无法确认"):
        preserve_before_overwrite(None, smb, entry)
    smb.unknown.clear()
    smb.files[entry.remote_path] = b"old"
    with pytest.raises(VersionError, match="版本库不可用"):
        preserve_before_overwrite(None, smb, entry)


def test_confirmed_upload_preserves_remote_and_uses_snapshot_time(project):
    smb = FakeSMB()
    name = "report.docx"
    local = project / name
    local.write_bytes(b"new")
    mtime = local.stat().st_mtime_ns
    store = open_version_store(project)
    remote = f"{smb.target}/{name}"
    smb.files[remote] = b"old"

    def verify_before_write(source, path, kwargs):
        assert path == remote
        assert Path(source).is_relative_to(store.history)
        file_id = store.list_files()[0]["id"]
        assert {item["sha256"] for item in store.versions(file_id)} == {digest(b"new"), digest(b"old")}
        local.write_bytes(b"replaced after staging")
        os.utime(local, ns=(mtime + 100, mtime + 100))
        assert kwargs["mtime_ns"] == mtime

    smb.on_upload = verify_before_write
    plan = UploadPlan("task", "draft", 1, str(project), UploadTarget(smb.target), (name,),
                      {name: ExpectedVersion(digest(b"new"), digest(b"old"))})
    result = apply_upload(plan, smb=smb, store=store)
    assert result.status == "completed"
    assert result.done_items == [name]
    assert smb.files[remote] == b"new"
    assert smb.calls == [("read", remote), ("upload", remote)]
    version = next(item for item in store.versions(store.list_files()[0]["id"])
                   if item["sha256"] == digest(b"new"))
    assert store.sent_targets(version["id"])[0]["target"] == remote


def test_foreign_create_pauses_and_does_not_checkpoint(project):
    smb = FakeSMB()
    smb.create_won = False
    plan = UploadPlan("task", "draft", 1, str(project), UploadTarget("在办", new_folder_name="P002 项目"),
                      (), project_codes=("P002",))
    checkpoints = []
    result = apply_upload(plan, smb=smb, store=None,
                          checkpoint=UploadCheckpoint(folder_created=checkpoints.append))
    assert result.status == "paused"
    assert not result.folder_created and not checkpoints
    assert smb.calls == [("list", "在办"), ("create", "在办/P002 项目")]


def test_partial_upload_checkpoint_and_retry_then_pause(project):
    smb = FakeSMB()
    names = ("a.bin", "b.bin", "c.bin")
    for name in names:
        (project / name).write_bytes(b"new")
    plan = UploadPlan("task", "draft", 1, str(project), UploadTarget(smb.target), names,
                      {name: ExpectedVersion(digest(b"new"), None) for name in names},
                      kept_items=("c.bin",))
    smb.failure.add(f"{smb.target}/b.bin")
    done = []
    first = apply_upload(plan, smb=smb, store=None, checkpoint=done.append)
    assert (first.status, first.done_items, first.failed, first.kept) == (
        "failed", ["a.bin"], ["b.bin"], ["c.bin"],
    )
    assert done == ["a.bin"]
    plan = replace(plan, done_items=tuple(done))
    paused = apply_upload(plan, smb=smb, store=None, control=lambda: "pause")
    assert paused.status == "paused"
    smb.failure.clear()
    smb.calls.clear()
    last = apply_upload(plan, smb=smb, store=None, checkpoint=done.append)
    assert last.status == "completed"
    assert done == ["a.bin", "b.bin"]
    assert smb.calls == [("upload", f"{smb.target}/b.bin")]


def test_create_checkpoints_only_own_directory_and_rejects_candidate(project):
    smb = FakeSMB()
    plan = UploadPlan("task", "draft", 1, str(project), UploadTarget("在办", new_folder_name="P002 项目"),
                      (), project_codes=("P002",))
    checkpoints = []
    checkpoint = UploadCheckpoint(folder_created=checkpoints.append)
    smb.listing = [{"name": "P002 另一份", "is_dir": True}]
    assert apply_upload(plan, smb=smb, store=None, checkpoint=checkpoint).status == "paused"
    assert smb.calls == [("list", "在办")] and not checkpoints
    smb.listing = []
    result = apply_upload(plan, smb=smb, store=None, checkpoint=checkpoint)
    assert result.folder_created and checkpoints == ["在办/P002 项目"]


def test_confirmed_upload_pauses_on_stale_source_or_unprotected_overwrite(project):
    smb = FakeSMB()
    name = "report.docx"
    local = project / name
    local.write_bytes(b"edited")
    store = open_version_store(project)
    remote = f"{smb.target}/{name}"
    smb.files[remote] = b"old"
    plan = UploadPlan("task", "draft", 1, str(project), UploadTarget(smb.target), (name,),
                      {name: ExpectedVersion(digest(b"new"), digest(b"old"))})
    assert apply_upload(plan, smb=smb, store=store).status == "paused"
    assert not smb.calls
    local.write_bytes(b"new")
    smb.upload_if_unchanged = None
    assert apply_upload(plan, smb=smb, store=store).status == "paused"
    assert not smb.calls
    assert smb.files[remote] == b"old"


def test_smb_upload_does_not_recreate_missing_project(tmp_path, monkeypatch):
    from pybase.smb import upload

    class Adapter(upload.UploadMixin):
        _kw = {}
        _encrypted = False

        def _ensure_connection(self):
            pass

        def _unc(self, path):
            return path

        def _safe_delete(self, path):
            pass

        def disconnect(self):
            pass

    local = tmp_path / "report.docx"
    local.write_bytes(b"new")
    monkeypatch.setattr(upload.smbpath, "isdir", lambda path: False)

    def unexpected(*args, **kwargs):
        pytest.fail("目标项目消失后仍然写入了 SMB")

    monkeypatch.setattr(upload.smbclient, "mkdir", unexpected)
    monkeypatch.setattr(upload.smbclient, "makedirs", unexpected)
    monkeypatch.setattr(upload.smbclient, "open_file", unexpected)
    result = Adapter().upload_to_project(str(local), "在办/P001/报告/report.docx",
                                         project_root="在办/P001", max_retries=0)
    assert not result["success"]
    assert "传档目标已不存在" in result["message"]


def test_smb_upload_of_confirmed_absent_file_uses_nonreplacing_rename(tmp_path, monkeypatch):
    import errno
    from types import SimpleNamespace

    from pybase.smb import upload

    class Adapter(upload.UploadMixin):
        _kw = {}
        _encrypted = False

        def _ensure_connection(self):
            pass

        def _unc(self, path):
            return path

        def _safe_delete(self, path):
            pass

        def disconnect(self):
            pass

    local = tmp_path / "report.docx"
    local.write_bytes(b"new")
    staged = tmp_path / "stage"
    remote = "在办/P001/report.docx"
    monkeypatch.setattr(upload.smbpath, "isdir", lambda path: True)
    monkeypatch.setattr(upload.smbclient, "open_file", lambda path, **kwargs: staged.open("wb"))
    monkeypatch.setattr(upload.smbclient, "stat", lambda path: SimpleNamespace(st_size=3))

    def collision(src, dst):
        assert dst == remote and src != dst and staged.read_bytes() == b"new"
        raise FileExistsError(errno.EEXIST, "目标在提交前出现")

    def unexpected(*args, **kwargs):
        pytest.fail("新文件上传对已有对象执行了覆盖")

    monkeypatch.setattr(upload.smbclient, "rename", collision)
    monkeypatch.setattr(upload.smbclient, "replace", unexpected)
    result = Adapter().upload_to_project(str(local), remote, project_root="在办/P001",
                                         replace_existing=False)
    assert not result["success"] and result["conflict"]
