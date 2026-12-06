import hashlib
import os

import pytest

from pybase.wechat import open_media_file, open_media_resolved, resolve_media_path
from pybase.wechat.archive import Archive, file_metadata
from pybase.wechat.query import file_md5s


@pytest.fixture
def account(tmp_path):
    root = tmp_path / "wxid"
    media = root / "msg" / "file" / "2026-12" / "报告.pdf"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"report")
    return root, media


def test_resolve_and_open_media_path(account):
    root, media = account
    rel = str(media.relative_to(root))
    assert resolve_media_path(root, rel) == str(media.resolve())
    assert resolve_media_path(root, str(media)) == str(media.resolve())
    (root / "inside").symlink_to(media)
    with open_media_file(root, "inside") as file:
        assert file.read() == b"report"


def test_open_media_excludes_db_directory_and_aliases(account):
    root, media = account
    db_dir = root / "db_storage"
    db_dir.mkdir()
    db = db_dir / "message.db"
    db.write_bytes(b"private")
    (root / "alias").symlink_to(db)
    (db_dir / "alias-out").symlink_to(media)
    for path in ("alias", "db_storage/alias-out", str(db)):
        with pytest.raises(ValueError):
            with open_media_file(root, path, exclude_root_dirs=("db_storage",)):
                pytest.fail("opened an excluded file")
    with open_media_file(root, str(media), exclude_root_dirs=("db_storage",)) as file:
        assert file.read() == b"report"


def test_resolve_rejects_traversal(account):
    root, _ = account
    (root.parent / "outside").write_bytes(b"private")
    with pytest.raises(ValueError):
        resolve_media_path(root, "../outside")


def test_resolve_rejects_symlink_escape(account):
    root, _ = account
    outside = root.parent / "outside"
    outside.write_bytes(b"private")
    (root / "link").symlink_to(outside)
    with pytest.raises(ValueError):
        resolve_media_path(root, "link")


def test_resolve_rejects_absolute_sibling_with_same_prefix(account):
    root, _ = account
    sibling = root.with_name(root.name + "-other")
    sibling.mkdir()
    outside = sibling / "outside"
    outside.write_bytes(b"private")
    with pytest.raises(ValueError):
        resolve_media_path(root, str(outside))


@pytest.mark.parametrize("rel", ["missing", "msg", ".", "pipe"])
def test_resolve_rejects_missing_or_non_regular(account, rel):
    root, _ = account
    os.mkfifo(root / "pipe")
    with pytest.raises(ValueError):
        resolve_media_path(root, rel)


def _file_xml(md5, size="1", ext="docx"):
    return (f"<appmsg><title>t.docx</title><type>6</type><appattach><totallen>{size}</totallen>"
            f"<fileext>{ext}</fileext></appattach><md5>{md5}</md5></appmsg>")


def test_file_metadata_reads_only_the_appmsg_hash():
    md5 = "A" * 32
    xml = _file_xml(md5, "224552").replace("</appattach>", f"<md5>{'B' * 32}</md5></appattach>")
    assert file_metadata(f"wxid_sender:\n<msg>{xml}</msg>") == {
        "md5": md5.lower(), "size": 224552, "ext": "docx",
    }
    assert file_metadata(_file_xml("invalid", "unknown", "")) == {"md5": None, "size": None, "ext": None}
    assert file_metadata("<appmsg>") == {"md5": None, "size": None, "ext": None}


def test_resolved_file_matches_archive_content(tmp_path):
    root = tmp_path / "wxid"
    rel = "msg/file/2026-11/t.docx"
    original = root / rel
    original.parent.mkdir(parents=True)
    original.write_bytes(b"A")
    renamed = original.with_name("t(1).docx")
    renamed.write_bytes(b"B")
    a, b = [hashlib.md5(data, usedforsecurity=False).hexdigest() for data in (b"A", b"B")]
    archive = tmp_path / "archive.sqlite"
    with Archive(archive) as db:
        db.conn.executemany("INSERT INTO messages (chat, local_id, media_kind, media_path, raw) VALUES (?, ?, ?, ?, ?)",
                            [("target", 1, "file", rel, _file_xml(b.upper()).encode()),
                             ("target", 2, "file", rel, _file_xml(b)),
                             ("target", 3, "video", rel, _file_xml(a)),
                             ("other", 1, "file", rel, _file_xml(a)),
                             ("both", 1, "file", rel, _file_xml(a)),
                             ("both", 2, "file", rel, _file_xml(b))])
        db.conn.commit()
    md5s = file_md5s(archive, "target", rel)
    assert md5s == {b}
    assert file_md5s(archive, "both", rel) == {a, b}
    assert file_md5s(archive, "missing", rel) == set()
    with open_media_resolved(root, rel, md5s=md5s) as (file, name):
        assert name == "t(1).docx" and file.read() == b"B"
    with open_media_resolved(root, rel, md5s={a, b}) as (file, name):
        assert name == "t.docx" and file.read() == b"A"
    with pytest.raises(ValueError):
        with open_media_resolved(root, rel, md5s={"0" * 32}):
            pytest.fail("opened a file with the wrong hash")

    original.unlink()
    renamed.rename(renamed.with_name("截断.DOCX"))
    renamed.write_bytes(b"B")
    with open_media_resolved(root, rel, md5s={a, b}) as (file, name):
        assert name in {"t(1).docx", "截断.DOCX"} and file.read() == b"B"
    renamed.write_bytes(b"A")
    with pytest.raises(ValueError):
        with open_media_resolved(root, rel, md5s={a, b}):
            pytest.fail("opened one of two distinct matching files")


def test_resolved_file_name_and_size_fallback(account):
    root, original = account
    rel = str(original.relative_to(root))
    renamed = original.with_name("报告(4)(1).pdf")
    original.rename(renamed)
    original.with_name("报告2.pdf").write_bytes(b"ignore")
    with open_media_resolved(root, rel) as (file, name):
        assert name == renamed.name and file.read() == b"report"
    original.with_name("报告(2).pdf").write_bytes(b"short")
    with pytest.raises(ValueError):
        with open_media_resolved(root, rel):
            pytest.fail("opened an ambiguous variant")
    with open_media_resolved(root, rel, size=6) as (file, name):
        assert name == renamed.name and file.read() == b"report"
    with pytest.raises(ValueError):
        with open_media_resolved(root, rel, size=4):
            pytest.fail("opened a variant with the wrong size")


def test_resolved_file_does_not_follow_links_or_scan_excluded_directories(account):
    root, original = account
    db_dir = root / "db_storage"
    db_dir.mkdir()
    (db_dir / "报告(1).pdf").write_bytes(b"private")
    (root / "db-alias").symlink_to(db_dir, target_is_directory=True)
    (root / "month-link").symlink_to(original.parent, target_is_directory=True)
    original.with_name("missing(1).pdf").symlink_to(original)
    original.with_name("missing(2).pdf").symlink_to(db_dir / "报告(1).pdf")
    outside = root.parent / "outside.pdf"
    outside.write_bytes(b"private")
    original.with_name("missing(3).pdf").symlink_to(outside)

    for path in ("db_storage/报告.pdf", "db-alias/报告.pdf", "month-link/报告.pdf",
                 str(original.with_name("missing.pdf")), str(outside), "../outside.pdf"):
        with pytest.raises((OSError, ValueError)):
            with open_media_resolved(root, path, exclude_root_dirs=("db_storage",)):
                pytest.fail("opened through an unsafe path")


def test_resolved_file_md5_respects_size_limit(account):
    root, original = account
    with original.open("wb") as file:
        file.truncate((200 << 20) + 1)
    with pytest.raises(ValueError):
        with open_media_resolved(root, str(original), md5s={"0" * 32}):
            pytest.fail("opened an oversized file for MD5 matching")
