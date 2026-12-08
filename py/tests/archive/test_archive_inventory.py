import hashlib

import pytest

from pybase.archive.conflicts import FileConflict, recheck_identical
from pybase.archive.inventory import (
    Inventory, InventoryEntry, InventoryScope, InventorySource,
    compare_inventories, read_inventory, sha256_of, validate_relative_path,
)


class FakeSMB:
    def __init__(self, tree, documents=None):
        self.tree = tree
        self.documents = documents or {}
        self.calls = []

    def list_dir(self, path):
        self.calls.append(path)
        content = self.tree[path]
        if isinstance(content, Exception):
            raise content
        return content

    def download_file(self, path):
        return self.documents[path]


def entry(name, *, is_dir=False, size=3, modified_at="2026-01-02T03:04:05"):
    return {"name": name, "is_dir": is_dir, "size": size, "modified_at": modified_at}


def states(table):
    return {row.rel_path: row.state for row in table.rows}


def test_inventory_distinguishes_confirmed_content_from_matching_metadata(tmp_path):
    report = tmp_path / "报告.docx"
    report.write_bytes(b"new")
    local = read_inventory(InventorySource("local", tmp_path), scope="documents")
    target = InventorySource("target", "在办/P1", "working")
    smb = FakeSMB(
        {target.path: [entry(report.name, modified_at=local.entries[0].mtime)]},
        {f"{target.path}/{report.name}": b"old"},
    )
    remote = read_inventory(target, scope="documents", smb=smb)

    assert states(compare_inventories([local, remote])) == {report.name: "probably_same"}
    fingerprints = {("local", report.name): sha256_of(report),
                    ("target", report.name): hashlib.sha256(smb.download_file(f"{target.path}/{report.name}")).hexdigest()}
    assert states(compare_inventories([local, remote], fingerprints=fingerprints)) == {report.name: "different"}
    fingerprints["target", report.name] = fingerprints["local", report.name]
    row, = compare_inventories([local, remote], fingerprints=fingerprints).rows
    assert row.state == "same"
    assert row.selected == "keep_server"


def test_inventory_compares_all_sources_without_treating_failed_paths_as_absent(tmp_path):
    (tmp_path / "子目录").mkdir()
    (tmp_path / "子目录" / "报告.docx").write_bytes(b"here")
    local = read_inventory(InventorySource("local", tmp_path), scope="all")
    smb = FakeSMB({"公/P1": [entry("别的.pdf")], "个/P1": [entry("子目录", is_dir=True)],
                   "个/P1/子目录": PermissionError("没有权限"), "档/P1": []})
    public = read_inventory(InventorySource("public", "公/P1", "working"), scope="all", smb=smb)
    personal = read_inventory(InventorySource("personal", "个/P1", "working_personal"), scope="all", smb=smb)
    vault = read_inventory(InventorySource("vault", "档/P1", "vault"), scope="all", smb=smb)

    table = compare_inventories([local, public, personal, vault])
    assert table.incomplete_sources == ("personal",)
    assert states(table) == {"子目录/报告.docx": "unread", "别的.pdf": "missing"}
    report = next(row for row in table.rows if row.rel_path == "子目录/报告.docx")
    assert [variant.availability for variant in report.variants] == ["present", "missing", "unread", "missing"]
    assert not report.allowed_choices
    assert smb.calls == ["公/P1", "个/P1", "个/P1/子目录", "档/P1"]


def test_inventory_reports_case_and_file_directory_conflicts_individually():
    here = Inventory(InventorySource("local", "/project"), (
        InventoryEntry("资料/A.pdf", 3), InventoryEntry("冲突.docx", 3), InventoryEntry("正常.pdf", 3),
    ))
    there = Inventory(InventorySource("remote", "公/P1", "working"), (
        InventoryEntry("资料/a.pdf", 3), InventoryEntry("冲突.docx/附录.pdf", 3),
    ))
    table = compare_inventories([here, there])
    assert {(error.rel_path, error.kind) for error in table.errors} == {
        ("资料/A.pdf", "case_conflict"), ("冲突.docx", "file_directory_conflict"),
    }
    assert states(table) == {"正常.pdf": "missing"}


def test_scoped_inventory_ignores_history_and_unselected_remote_subtrees():
    source = InventorySource("remote", "公/P1", "working")
    smb = FakeSMB({source.path: [entry("听证", is_dir=True), entry("报告", is_dir=True)],
                   f"{source.path}/报告": [entry("报告.docx"), entry("历史版本", is_dir=True), entry("~临时.docx")]})
    got = read_inventory(source, scope=InventoryScope(paths=("报告",)), smb=smb)
    assert {item.rel_path for item in got.entries} == {"报告", "报告/报告.docx"}
    assert smb.calls == [source.path, f"{source.path}/报告"]
    assert not got.errors
    local = Inventory(InventorySource("local", "/project"), (InventoryEntry("听证/范围外.docx", 3),))
    table = compare_inventories([got, local])
    assert states(table)["听证/范围外.docx"] == "unread"


def test_inventory_skips_legacy_backups_and_rejects_external_project_links(tmp_path):
    project = tmp_path / "项目"
    other = project / "6-其他"
    other.mkdir(parents=True)
    (other / "报告_20260102-112233-2.docx").write_bytes(b"history")
    (tmp_path / "外部.docx").write_bytes(b"external")
    (project / "链接.docx").symlink_to(tmp_path / "外部.docx")
    (project / "范围外.zip").symlink_to(tmp_path / "外部.docx")
    got = read_inventory(InventorySource("local", project), scope="documents")
    assert {item.rel_path for item in got.entries} == {"6-其他"}
    assert got.unread == ("链接.docx",)
    assert got.errors[0].kind == "read_error"


@pytest.mark.parametrize("path", ["../escape", "a/../escape", "/path", "C:/path", "a/\x00b", "."])
def test_relative_paths_cannot_escape_scope(path):
    with pytest.raises(ValueError):
        validate_relative_path(path)


def test_remote_entry_cannot_redirect_inventory_to_another_project():
    source = InventorySource("remote", "在办/P1", "working")
    smb = FakeSMB({source.path: [entry("../P2", is_dir=True), entry("报告.docx")]})
    inventory = read_inventory(source, scope="all", smb=smb)
    assert smb.calls == [source.path]
    assert [item.rel_path for item in inventory.entries] == ["报告.docx"]
    assert inventory.errors[0].kind == "invalid_path"


def test_compat_conflicts_use_md5_without_changing_rpc_shape():
    conflict = FileConflict("/project/a.docx", "在办/P1/a.docx", "a.docx", "a.docx",
                            "identical", 3, "2026-01-02T03:04:05", 3)
    got, = recheck_identical([conflict], local_digest=lambda path: hashlib.md5(b"new").hexdigest(),
                             remote_digest=lambda path: hashlib.md5(b"old").hexdigest())
    assert got == {**conflict.to_dict(), "conflict_type": "local_newer",
                   "note": "大小一样但 MD5 不同", "md5_mismatch": True}


def test_scoped_inventory_reports_case_variants_and_blocking_ancestor_files():
    scope = InventoryScope(paths=("Docs/报告.docx", "Logs/日报.docx"))
    local = Inventory(InventorySource("local", "/project"), (
        InventoryEntry("Docs/报告.docx", 3), InventoryEntry("Logs/日报.docx", 3),
    ), scope=scope)
    source = InventorySource("remote", "公/P1", "working")
    smb = FakeSMB({source.path: [entry("docs", is_dir=True), entry("Logs")],
                   f"{source.path}/docs": [entry("报告.docx")]})
    remote = read_inventory(source, scope=scope, smb=smb)
    got = compare_inventories([local, remote])
    assert {(issue.rel_path, issue.kind) for issue in got.errors} == {
        ("Docs", "case_conflict"), ("Docs/报告.docx", "case_conflict"), ("Logs", "file_directory_conflict"),
    }
    assert not got.rows
