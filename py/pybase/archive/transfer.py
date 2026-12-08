"""执行已确认的上传计划。宿主负责保存确认、目标以及续传进度。"""

import hashlib
import logging
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable, Literal, Mapping

from .backup import OverwriteEntry, preserve_before_overwrite
from .inventory import sha256_of, validate_relative_path
from .lookup import _code_pattern, _name_status
from .models import Place
from .paths import is_history_path
from .target import folder_name
from .versions import VersionError, is_document

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class UploadTarget:
    path: str
    place: Place = "working"
    new_folder_name: str | None = None


@dataclass(frozen=True)
class ExpectedVersion:
    local_sha256: str
    remote_sha256: str | None  # None means explicitly confirmed absent


@dataclass(frozen=True)
class UploadPlan:
    task_id: str
    draft_id: str
    revision: int
    project_dir: str
    target: UploadTarget
    files: tuple[str, ...]
    expected_versions: Mapping[str, ExpectedVersion] = field(default_factory=dict)
    kept_items: tuple[str, ...] = ()
    done_items: tuple[str, ...] = ()
    project_codes: tuple[str, ...] = ()
    creation_roots: tuple[str, ...] = ()
    compatibility: bool = False


@dataclass(frozen=True)
class UploadProgress:
    file: Callable[[int, int, str], None] | None = None
    bytes: Callable[[int, int], None] | None = None


@dataclass(frozen=True)
class UploadCheckpoint:
    file_done: Callable[[str], None] | None = None
    folder_created: Callable[[str], None] | None = None


@dataclass
class UploadResult:
    status: Literal["completed", "failed", "paused", "canceled"]
    target_path: str
    total: int = 0
    uploaded: list[dict] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    done_items: list[str] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)
    folder_created: bool = False

    def legacy_result(self) -> dict:
        return {
            "success": not self.failed and self.status not in ("failed", "canceled"),
            "status": "completed" if self.status == "failed" and self.failed else self.status,
            "remote_folder": self.target_path,
            "total": self.total,
            "uploaded": len(self.uploaded),
            "skipped": len(self.kept),
            "failed": len(self.failed),
            "files": self.uploaded,
            "errors": self.errors,
        }


class _ConfirmationRequired(VersionError):
    pass


class SentLedgerMixin:
    """兼容 WebSubmit 的定版、时间戳和去向记录入口。"""

    def _preserve_remote_document(self, version_store, local_path, remote_path):
        return preserve_before_overwrite(
            version_store, self.client, OverwriteEntry(local_path, remote_path),
        )

    def _version_for_upload(self, version_store, local_path):
        return version_store.ensure_stored(local_path, source="archive-sent")

    def _local_times_for_upload(self, version):
        # 时间戳必须与上传快照来自同一次定版。
        metadata = version.get("metadata") or {}
        mtime_ns, size = metadata.get("local_mtime_ns"), metadata.get("local_size")
        if mtime_ns is None or size is None:
            return {}
        return {"mtime_ns": mtime_ns, "atime_ns": None, "birthtime": None}

    def _record_sent(self, version_store, version, remote_path):
        version_store.record_sent(version["id"], remote_path.replace("\\", "/").strip("/"))


class _Ledger(SentLedgerMixin):
    def __init__(self, smb):
        self.client = smb


def _legacy_files(project_dir, items):
    for rel_path in items:
        local_path = os.path.join(project_dir, rel_path)
        if os.path.isdir(local_path):
            for root, _, names in os.walk(local_path):
                for name in names:
                    if not name.startswith((".", "~")):
                        yield os.path.relpath(os.path.join(root, name), project_dir)
        elif os.path.exists(local_path):
            yield rel_path
        else:
            logger.warning("本地文件不存在: %s", local_path)


def _create_target(plan, smb):
    root, name = plan.target.path, plan.target.new_folder_name
    if plan.compatibility:
        target = f"{root}/{name}".strip("/")
        smb.mkdir(target)
        return target

    root = validate_relative_path(root) if root else ""
    if not name or name != validate_relative_path(name) or "/" in name:
        raise _ConfirmationRequired("新建项目目录名无效")
    codes = tuple(code.strip() for code in plan.project_codes if code.strip())
    code, _, short_name = name.rpartition(" ")
    try:
        valid_name = code in codes and folder_name(code, short_name) == name
    except ValueError:
        valid_name = False
    if not valid_name:
        raise _ConfirmationRequired("新建目录需要已确认的项目编号和目录名")
    pattern = _code_pattern(codes)
    roots = dict.fromkeys((root, *(validate_relative_path(path) for path in plan.creation_roots)))
    for candidate_root in roots:
        for entry in smb.list_dir(candidate_root):
            same_name = candidate_root == root and entry["name"].casefold() == name.casefold()
            same_project = entry["is_dir"] and _name_status(entry["name"], pattern)
            if same_name or same_project:
                raise _ConfirmationRequired("发现同名或同编号目录，请重新确认传档目标")
    target = f"{root}/{name}".strip("/")
    if not smb.mkdir_exclusive(target):
        raise _ConfirmationRequired("另一个客户端已创建同名目录，请重新确认传档目标")
    return target


def _validate_local(project_dir, rel_path):
    project = Path(project_dir).resolve()
    local = Path(project_dir) / rel_path
    if (not local.resolve().is_relative_to(project) or not local.is_file()
            or is_history_path(local)):
        raise _ConfirmationRequired("本机源文件已变更，请重新确认")
    return str(local)


def _stage_confirmed_file(store, ledger, local_path, expected, scratch):
    version = None
    if is_document(local_path):
        if store is None:
            raise VersionError("版本库不可用，无法定版")
        version = ledger._version_for_upload(store, local_path)
        if not version or version["sha256"] != expected.local_sha256:
            raise _ConfirmationRequired("本机版本已变更，请重新确认")
        source = version["snapshot_path"]
    else:
        source = os.path.join(scratch, os.path.basename(local_path))
        shutil.copy2(local_path, source)
    if sha256_of(source) != expected.local_sha256:
        raise _ConfirmationRequired("本机版本已变更，请重新确认")
    return source, version


def _write_confirmed(smb, store, ledger, target, local_path, remote_path, expected,
                     scratch, progress):
    if target and smb.exists(target) is not True:
        raise _ConfirmationRequired("无法确认传档目标仍在原位置")
    source, version = _stage_confirmed_file(store, ledger, local_path, expected, scratch)
    present = smb.exists(remote_path)
    if present is None or present != (expected.remote_sha256 is not None):
        raise _ConfirmationRequired("目标文件已变更或无法核实，请重新确认")
    times = ledger._local_times_for_upload(version) if version else {}
    if present:
        # The SMB adapter must enforce the expected digest through the commit.
        upload = getattr(smb, "upload_if_unchanged", None)
        if upload is None:
            raise _ConfirmationRequired("当前连接无法保护并发覆盖，请重新确认或保留服务器版本")
        data = smb.download_file(remote_path)
        if hashlib.sha256(data).hexdigest() != expected.remote_sha256:
            raise _ConfirmationRequired("目标文件已变更，请重新确认")
        if is_document(local_path):
            store.store_bytes(local_path, data, source="archive-before-overwrite",
                              metadata={"remote_path": remote_path})
        result = upload(source, remote_path, project_root=target,
                        expected_sha256=expected.remote_sha256,
                        byte_progress_callback=progress, **times)
    else:
        result = smb.upload_to_project(source, remote_path, project_root=target,
                                       replace_existing=False, byte_progress_callback=progress,
                                       **times)
    return result, version


def _write_legacy(smb, store, ledger, target, local_path, remote_path, progress):
    version, times = None, {}
    if store is not None:
        try:
            version = ledger._version_for_upload(store, local_path)
            if version is not None:
                times = ledger._local_times_for_upload(version)
        except Exception as exc:
            logger.warning("传档前留存版本失败（继续传档）: %s: %s", local_path, exc)
    source = version["snapshot_path"] if version is not None else local_path
    ledger._preserve_remote_document(store, local_path, remote_path)
    if target and hasattr(smb, "upload_to_project"):
        result = smb.upload_to_project(source, remote_path, project_root=target.replace("\\", "/"),
                                       byte_progress_callback=progress, **times)
    else:
        result = smb.upload_file(source, remote_path, byte_progress_callback=progress, **times)
    return result, version


def apply_upload(plan: UploadPlan, *, smb, store, progress=None, checkpoint=None,
                 control=None, ledger=None) -> UploadResult:
    """上传未完成、未跳过的文件，成功后立即通知宿主持久化断点。

    兼容策略使用既有覆盖语义。确认计划的覆盖要求适配器实现条件写入。
    """
    if callable(progress):
        progress = UploadProgress(file=progress)
    if callable(checkpoint):
        checkpoint = UploadCheckpoint(file_done=checkpoint)
    progress = progress or UploadProgress()
    checkpoint = checkpoint or UploadCheckpoint()
    ledger = ledger if ledger is not None else _Ledger(smb)
    result = UploadResult("completed", plan.target.path, done_items=list(plan.done_items))
    if plan.target.place not in ("working", "working_personal"):
        result.status = "failed"
        result.errors.append({"file": plan.target.path, "error": "只能向在办目录传档"})
        return result

    if not plan.compatibility:
        try:
            if plan.target.path:
                result.target_path = validate_relative_path(plan.target.path)
            elif not plan.target.new_folder_name:
                raise ValueError("缺少已确认的目标项目目录")
        except ValueError as exc:
            result.status = "failed"
            result.errors.append({"file": plan.target.path, "error": str(exc)})
            return result
        action = control() if control else "continue"
        if action in ("pause", "cancel"):
            result.status = "paused" if action == "pause" else "canceled"
            return result

    if plan.target.new_folder_name:
        try:
            result.target_path = _create_target(plan, smb)
        except _ConfirmationRequired as exc:
            result.status = "paused"
            result.errors.append({"file": plan.target.new_folder_name, "error": str(exc)})
            return result
        except Exception as exc:
            result.status = "failed"
            result.errors.append({"file": plan.target.new_folder_name,
                                  "error": f"创建文件夹失败: {exc}"})
            return result
        result.folder_created = True
        if checkpoint.folder_created:
            checkpoint.folder_created(result.target_path)

    files = tuple(_legacy_files(plan.project_dir, plan.files)) if plan.compatibility else plan.files
    result.total = len(files)
    if plan.compatibility and callable(store):
        store = store()
    done = set(plan.done_items)
    kept = set(plan.kept_items)
    expected_versions = dict(plan.expected_versions)
    for index, rel_path in enumerate(files, 1):
        if rel_path in done:
            continue
        action = control() if control else "continue"
        if action in ("pause", "cancel"):
            result.status = "paused" if action == "pause" else "canceled"
            break
        if rel_path in kept:
            result.kept.append(rel_path)
            continue
        if progress.file:
            progress.file(index, result.total, os.path.basename(rel_path))
        try:
            if plan.compatibility:
                local = os.path.join(plan.project_dir, rel_path)
                remote = f"{result.target_path}/{rel_path}".replace("\\", "/")
                uploaded, version = _write_legacy(smb, store, ledger, result.target_path,
                                                  local, remote, progress.bytes)
            else:
                expected = expected_versions.get(rel_path)
                if expected is None:
                    raise _ConfirmationRequired("缺少已确认的文件版本")
                if validate_relative_path(rel_path) != rel_path:
                    raise _ConfirmationRequired("文件路径与确认时的路径不一致")
                local = _validate_local(plan.project_dir, rel_path)
                remote = f"{result.target_path}/{rel_path}".lstrip("/")
                with TemporaryDirectory(prefix="archive-upload-") as scratch:
                    uploaded, version = _write_confirmed(
                        smb, store, ledger, result.target_path, local, remote, expected,
                        scratch, progress.bytes)
            if uploaded.get("conflict") and not plan.compatibility:
                raise _ConfirmationRequired(uploaded.get("message", "传输期间目标发生变化，请重新确认"))
            if not uploaded["success"]:
                raise RuntimeError(uploaded.get("message", "未知错误"))
        except _ConfirmationRequired as exc:
            result.status = "paused"
            result.errors.append({"file": rel_path, "error": str(exc)})
            break
        except Exception as exc:
            result.failed.append(rel_path)
            result.errors.append({"file": rel_path, "error": str(exc)})
            continue

        result.uploaded.append({"local_path": local, "remote_path": remote, "size": uploaded["size"]})
        if version is not None:
            try:
                ledger._record_sent(store, version, remote)
            except Exception as exc:
                logger.warning("记录传档版本去向失败: %s -> %s: %s", local, remote, exc)
        result.done_items.append(rel_path)
        if not plan.compatibility:
            done.add(rel_path)
        if checkpoint.file_done:
            try:
                checkpoint.file_done(rel_path)
            except Exception as exc:
                result.errors.append({"file": rel_path, "error": str(exc)})
                if not plan.compatibility:
                    result.status = "paused"
                    break
                result.failed.append(rel_path)

    if result.status == "completed" and result.failed:
        result.status = "failed"
    return result
