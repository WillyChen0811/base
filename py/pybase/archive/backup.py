"""本机项目备份与远端文档覆盖保护。"""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .inventory import Inventory, InventorySource, read_inventory, validate_relative_path
from .paths import is_history_relpath
from .versions import VersionError, VersionStore, is_document


VersionRef = dict


@dataclass(frozen=True)
class OverwriteEntry:
    local_path: str
    remote_path: str


@dataclass(frozen=True)
class BackupItem:
    rel_path: str
    source_id: str
    outcome: Literal["created", "reused", "out_of_scope", "failed"]
    version_id: str | None = None
    sha256: str | None = None


@dataclass(frozen=True)
class BackupResult:
    state: Literal["ready", "failed"]
    history_path: str
    items: tuple[BackupItem, ...]
    errors: tuple[str, ...]


def prepare_backup(project_dir, inventory: Inventory | None, *, store: VersionStore, smb,
                   draft_id: str) -> BackupResult:
    """备份项目文档和已选中覆盖的目标文档。

    inventory 只含选中覆盖的目标版本。调用方可传 None 表示没有覆盖项。
    """
    project = Path(project_dir).absolute()
    history = str(store.history)
    if project.resolve() != store.root.resolve():
        return BackupResult("failed", history, (), ("版本库与正在操作的项目不一致",))
    project = store.root
    items = []
    errors = []

    def record(source_id, rel_path, save):
        try:
            version, created = save()
            items.append(BackupItem(rel_path, source_id, "created" if created else "reused",
                                    version["id"], version["sha256"]))
        except Exception as exc:
            items.append(BackupItem(rel_path, source_id, "failed"))
            errors.append(f"{source_id}/{rel_path}: {exc}")

    local = read_inventory(InventorySource("local", str(project)), scope="documents")
    errors.extend(f"{local.source.id}/{error.rel_path}: {error.message}" for error in local.errors)
    if local.unread and not local.errors:
        errors.extend(f"{local.source.id}/{path}: 无法读取" for path in local.unread)
    for entry in local.entries:
        if not entry.is_dir:
            record(local.source.id, entry.rel_path, lambda: store.capture(
                project / entry.rel_path, source="external",
                metadata={"draft_id": draft_id}, return_created=True))

    if inventory is not None:
        source = inventory.source
        is_target = source.kind in ("working", "working_personal")
        if is_target and (inventory.unread or inventory.errors):
            errors.append(f"{source.id}: 目标清单未读全")
        for entry in inventory.entries:
            if (not is_target or entry.is_dir or not is_document(entry.rel_path)
                    or is_history_relpath(entry.rel_path)):
                items.append(BackupItem(entry.rel_path, source.id, "out_of_scope"))
                continue

            def save_remote():
                rel_path = validate_relative_path(entry.rel_path)
                remote_root = validate_relative_path(source.path)
                remote_path = f"{remote_root}/{rel_path}"
                data = smb.download_file(remote_path)
                return store.store_bytes(
                    project / rel_path, data, source="archive-before-overwrite",
                    metadata={"remote_path": remote_path, "draft_id": draft_id},
                    return_created=True)

            record(source.id, entry.rel_path, save_remote)

    return BackupResult("failed" if errors else "ready", history, tuple(items), tuple(errors))


def preserve_before_overwrite(store: VersionStore | None, smb,
                              entry: OverwriteEntry) -> VersionRef | None:
    """写入文档前独立检查并留存远端正位版本。读取或留存失败时抛出异常。"""
    if not is_document(entry.local_path):
        return None
    exists = smb.exists(entry.remote_path)
    if exists is None:
        raise VersionError(f"无法确认远端文档是否存在，不能覆盖：{entry.remote_path}")
    if not exists:
        return None
    if store is None:
        raise VersionError(f"版本库不可用，不能留存远端旧文档：{entry.remote_path}")
    data = smb.download_file(entry.remote_path)
    return store.store_bytes(
        entry.local_path, data, source="archive-before-overwrite",
        metadata={"remote_path": entry.remote_path},
    )
