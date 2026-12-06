import os

import pytest

from pybase.wechat import open_media_file, resolve_media_path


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
