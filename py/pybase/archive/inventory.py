"""Read bounded project inventories and compare their metadata and fingerprints."""

from __future__ import annotations

import json
import os
import stat
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import Literal

from .paths import is_history_relpath
from .versions import _sha as sha256_of
from .versions import is_document, is_history_path

SourceKind = Literal["local", "working", "working_personal", "vault"]
RowState = Literal["same", "different", "missing", "unread", "probably_same"]
Availability = Literal["present", "missing", "unread"]


def validate_relative_path(path: str) -> str:
    """Normalize separators and reject paths that can address a different root."""
    value = os.fspath(path).replace("\\", "/")
    parts = value.split("/")
    if value.startswith("/") or "\0" in value or ".." in parts or any(
            PureWindowsPath(part).drive for part in parts):
        raise ValueError(f"无效的项目相对路径：{path}")
    value = "/".join(part for part in parts if part and part != ".")
    if not value:
        raise ValueError(f"无效的项目相对路径：{path}")
    return value


def to_seconds(value) -> str:
    """Use the same second-level timestamp format for local and SMB metadata."""
    if value in (None, ""):
        return ""
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value).isoformat(timespec="seconds")
    return str(value)[:19]


def _below(rel: str, prefix: str) -> bool:
    return prefix in ("", ".") or rel == prefix or rel.startswith(prefix + "/")


@dataclass(frozen=True)
class InventorySource:
    id: str
    path: str
    kind: SourceKind = "local"


@dataclass(frozen=True)
class InventoryScope:
    documents_only: bool = False
    paths: tuple[str, ...] = ()

    def __post_init__(self):
        object.__setattr__(self, "paths", tuple(validate_relative_path(path) for path in self.paths))

    def covers(self, path: str) -> bool:
        if self.documents_only and not is_document(path):
            return False
        key = _fold_path(path)
        return not self.paths or any(_below(key, _fold_path(selected)) for selected in self.paths)

    def includes_dir(self, path: str) -> bool:
        key = _fold_path(path)
        return not self.paths or any(_below(key, selected) or _below(selected, key)
                                     for selected in map(_fold_path, self.paths))

    def includes_file(self, path: str) -> bool:
        # A file blocking an ancestor of a selected path must still be compared.
        key = _fold_path(path)
        return self.covers(path) or any(_below(_fold_path(selected), key)
                                        for selected in self.paths)


@dataclass(frozen=True)
class InventoryEntry:
    rel_path: str
    size: int
    mtime: str = ""
    is_dir: bool = False


@dataclass(frozen=True)
class InventoryIssue:
    kind: Literal["read_error", "invalid_path", "duplicate_path", "case_conflict", "file_directory_conflict"]
    rel_path: str
    message: str
    source_ids: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class Inventory:
    source: InventorySource
    entries: tuple[InventoryEntry, ...]
    unread: tuple[str, ...] = ()
    errors: tuple[InventoryIssue, ...] = ()
    scope: InventoryScope = InventoryScope()


@dataclass(frozen=True)
class FileVariant:
    variant_id: str
    source_id: str
    availability: Availability
    size: int | None = None
    mtime: str = ""
    digest: str | None = None
    snapshot_ref: str | None = None
    can_open: bool = False


@dataclass(frozen=True)
class ConflictRow:
    row_id: str
    rel_path: str
    kind: Literal["file"]
    variants: tuple[FileVariant, ...]
    state: RowState
    allowed_choices: tuple[str, ...] = ()
    selected: str | None = None


@dataclass(frozen=True)
class ConflictTable:
    sources: tuple[InventorySource, ...]
    rows: tuple[ConflictRow, ...]
    incomplete_sources: tuple[str, ...] = ()
    errors: tuple[InventoryIssue, ...] = ()
    draft_id: str | None = None
    revision: int = 0


def _is_junk(name: str) -> bool:
    return name.startswith((".", "~"))


def _in_scope(rel: str, is_dir: bool, scope: InventoryScope) -> bool:
    return scope.includes_dir(rel) if is_dir else scope.includes_file(rel)


def _child_rel(parent: str, name: str) -> str:
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        raise ValueError(f"无效的项目条目名：{name}")
    return validate_relative_path(f"{parent}/{name}" if parent else name)


def _read_local(root, scope, report):
    root = os.path.abspath(root)
    real_root = Path(os.path.realpath(root))
    pending = [(root, "")]
    while pending:
        folder, parent = pending.pop()
        try:
            if not Path(os.path.realpath(folder)).is_relative_to(real_root):
                raise OSError(f"项目内链接指向项目外：{folder}")
            with os.scandir(folder) as listing:
                children = list(listing)
        except OSError as exc:
            report(parent, exc)
            continue
        for child in children:
            if _is_junk(child.name) or is_history_path(child.path):
                continue
            try:
                rel = _child_rel(parent, child.name)
            except ValueError as exc:
                report(parent, exc, kind="invalid_path")
                continue
            if not scope.includes_dir(rel):
                continue
            try:
                if not _in_scope(rel, child.is_dir(), scope):
                    continue
                if child.is_symlink():
                    raise OSError(f"不通过项目内符号链接读取档案：{child.path}")
                info = child.stat(follow_symlinks=False)
                is_dir = stat.S_ISDIR(info.st_mode)
                if is_dir:
                    pending.append((child.path, rel))
                elif not stat.S_ISREG(info.st_mode):
                    raise OSError(f"不是普通文件：{child.path}")
            except OSError as exc:
                report(rel, exc)
                continue
            yield InventoryEntry(rel, 0 if is_dir else info.st_size, to_seconds(info.st_mtime), is_dir)


def _read_remote(root, scope, list_dir, report):
    pending = [""]
    visited = set()
    while pending:
        parent = pending.pop()
        if parent in visited:
            continue
        visited.add(parent)
        remote = f"{root}/{parent}" if parent else root
        try:
            children = list(list_dir(remote))
        except Exception as exc:
            report(parent, exc)
            continue
        for child in children:
            name = child.get("name") or ""
            if name in (".", ".."):
                continue
            try:
                rel = _child_rel(parent, name)
            except ValueError as exc:
                report(parent, exc, kind="invalid_path")
                continue
            is_dir = bool(child.get("is_dir"))
            if _is_junk(name) or is_history_relpath(rel) or not _in_scope(rel, is_dir, scope):
                continue
            if is_dir:
                pending.append(rel)
            try:
                size = 0 if is_dir else int(child["size"])
                if size < 0:
                    raise ValueError("文件大小为负数")
            except (KeyError, TypeError, ValueError) as exc:
                report(rel, exc)
                continue
            yield InventoryEntry(rel, size, to_seconds(child.get("modified_at")), is_dir)


def read_inventory(source: InventorySource, *, scope: InventoryScope | Literal["all", "documents"],
                   smb=None) -> Inventory:
    """Read metadata in one local project or one SMB project subtree.

    The source is host-selected. Passing scoped paths limits traversal and keeps
    paths outside that scope from being reported as absent during comparison.
    Failed reads are recorded at their relative file or directory prefix.
    """
    if scope in ("all", "documents"):
        scope = InventoryScope(documents_only=(scope == "documents"))
    if not isinstance(scope, InventoryScope):
        raise ValueError(f"未知的清单范围：{scope}")
    unread = []
    errors = []

    def report(rel, exc, *, kind="read_error"):
        unread.append(rel)
        errors.append(InventoryIssue(kind, rel, str(exc), (source.id,)))

    if source.kind == "local":
        if not source.path:
            raise ValueError("本地项目目录为空")
        entries = _read_local(source.path, scope, report)
    else:
        if smb is None:
            raise ValueError("读取远端项目清单需要 SMB 连接")
        entries = _read_remote(validate_relative_path(source.path), scope, smb.list_dir, report)
    return Inventory(source, tuple(entries), tuple(dict.fromkeys(unread)), tuple(errors), scope)


def _fold_path(path: str) -> str:
    return unicodedata.normalize("NFC", path).casefold()


def _row_state(variants: tuple[FileVariant, ...]) -> RowState:
    if any(v.availability == "unread" for v in variants):
        return "unread"
    if any(v.availability == "missing" for v in variants):
        return "missing"
    digests = {v.digest for v in variants if v.digest}
    if len({v.size for v in variants}) > 1 or len(digests) > 1:
        return "different"
    if len(digests) == 1 and all(v.digest for v in variants):
        return "same"
    if len({v.mtime for v in variants if v.mtime}) > 1:
        return "different"
    return "probably_same"


def _row_choices(sources, variants, state):
    local = [v for s, v in zip(sources, variants) if s.kind == "local"]
    writable = [v for s, v in zip(sources, variants) if s.kind in ("working", "working_personal")]
    if len(sources) != 2 or len(local) != 1 or len(writable) != 1:
        return (), None
    here, there = local[0], writable[0]
    if here.availability == "unread" or there.availability == "unread":
        return (), None
    choices = tuple(choice for variant, choice in ((here, "upload_local"), (there, "keep_server"))
                    if variant.availability == "present")
    selected = "keep_server" if "keep_server" in choices and (state == "same" or len(choices) == 1) else None
    return choices, selected


def _collect_entries(inventories):
    entries = defaultdict(list)
    errors = []
    for inventory in inventories:
        implied_dirs = set()
        for entry in inventory.entries:
            try:
                rel = validate_relative_path(entry.rel_path)
            except ValueError as exc:
                errors.append(InventoryIssue("invalid_path", entry.rel_path, str(exc), (inventory.source.id,)))
                continue
            entries[_fold_path(rel)].append((inventory.source.id, rel, entry))
            # Explicit directory rows can be omitted from externally supplied inventories.
            parent = rel.rpartition("/")[0]
            while parent and parent not in implied_dirs:
                implied_dirs.add(parent)
                entries[_fold_path(parent)].append((inventory.source.id, parent, None))
                parent = parent.rpartition("/")[0]
    return entries, errors


def _path_issues(entries):
    errors = []
    for group in entries.values():
        paths = tuple(sorted({rel for _, rel, _ in group}))
        sources = tuple(sorted({sid for sid, _, _ in group}))
        actual = [(sid, rel) for sid, rel, entry in group if entry is not None]
        kinds = {entry is None or entry.is_dir for _, _, entry in group}
        if len(paths) > 1:
            errors.append(InventoryIssue("case_conflict", paths[0], "相对路径存在大小写或 Unicode 冲突",
                                         sources, paths))
        if len(kinds) > 1:
            errors.append(InventoryIssue("file_directory_conflict", paths[0], "文件与目录同名", sources, paths))
        if len(set(actual)) != len(actual):
            errors.append(InventoryIssue("duplicate_path", paths[0], "同一来源出现重复相对路径", sources, paths))
    return errors


def _blocked_path(path: str, conflicts: set[str]) -> bool:
    while path:
        if path in conflicts:
            return True
        path = path.rpartition("/")[0]
    return False


def compare_inventories(inventories: Iterable[Inventory], *,
                        fingerprints: Mapping[tuple[str, str], str] | None = None) -> ConflictTable:
    """Compare without I/O. Fingerprints are keyed by (source id, relative path).

    Unread prefixes and paths outside a source's scope are unknown, even when
    another source supplied a matching path. Conflicting paths are reported
    separately from file rows and cannot generate choices.
    """
    inventories = tuple(inventories)
    sources = tuple(inventory.source for inventory in inventories)
    if len({source.id for source in sources}) != len(sources):
        raise ValueError("比对清单的来源标识不能重复")
    entries, invalid = _collect_entries(inventories)
    conflicts = _path_issues(entries)
    blocked = {_fold_path(issue.rel_path) for issue in conflicts}
    errors = tuple(issue for inventory in inventories for issue in inventory.errors) + tuple(invalid + conflicts)
    incomplete = {inventory.source.id for inventory in inventories if inventory.unread or inventory.errors}
    incomplete.update(source for issue in invalid for source in issue.source_ids)
    fingerprints = fingerprints or {}
    rows = []
    for key, group in sorted(entries.items()):
        if _blocked_path(key, blocked):
            continue
        files = {sid: entry for sid, _, entry in group if entry is not None and not entry.is_dir}
        if not files:
            continue
        rel = group[0][1]
        variants = []
        for inventory in inventories:
            sid = inventory.source.id
            entry = files.get(sid)
            variant_id = json.dumps([sid, rel], ensure_ascii=False, separators=(",", ":"))
            if entry is not None:
                variants.append(FileVariant(variant_id, sid, "present", entry.size, entry.mtime,
                                            fingerprints.get((sid, rel)), can_open=is_document(rel)))
            else:
                unknown = not inventory.scope.covers(rel) or any(_below(rel, prefix) for prefix in inventory.unread)
                if unknown:
                    incomplete.add(sid)
                variants.append(FileVariant(variant_id, sid, "unread" if unknown else "missing"))
        variants = tuple(variants)
        state = _row_state(variants)
        choices, selected = _row_choices(sources, variants, state)
        rows.append(ConflictRow(rel, rel, "file", variants, state, choices, selected))
    return ConflictTable(sources, tuple(rows), tuple(s.id for s in sources if s.id in incomplete), errors)
