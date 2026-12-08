"""pybase.smb.upload.upload_if_unchanged：覆盖已有文件前核对目标仍是确认过的那一版。替身 smbclient（UNC -> 本地临时目录），不连服务器。"""

import hashlib
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
pytest.importorskip("pybase._vendor.smbclient")

from pybase.smb import client as client_mod, download, upload  # noqa: E402
from pybase.smb.client import SMBClient  # noqa: E402

HEAD = "\\\\srv\\share"


class FakeSmbclient(types.SimpleNamespace):
    def __init__(self, base):
        super().__init__()
        self.base = base

    def _l(self, unc):
        assert unc.startswith(HEAD), unc
        return os.path.join(self.base, unc[len(HEAD):].replace("\\", "/").lstrip("/"))

    def open_file(self, unc, mode="rb", **kw):
        return open(self._l(unc), mode)

    def stat(self, unc, **kw):
        return os.stat(self._l(unc))

    def replace(self, a, b, **kw):
        os.replace(self._l(a), self._l(b))

    def rename(self, a, b, **kw):
        os.rename(self._l(a), self._l(b))

    def remove(self, unc, **kw):
        os.remove(self._l(unc))

    def makedirs(self, unc, exist_ok=False, **kw):
        os.makedirs(self._l(unc), exist_ok=exist_ok)

    def mkdir(self, unc, **kw):
        os.mkdir(self._l(unc))


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def c(tmp_path, monkeypatch):
    base = tmp_path / "share"
    base.mkdir()
    fake = FakeSmbclient(str(base))
    for mod in (upload, download, client_mod):
        monkeypatch.setattr(mod, "smbclient", fake, raising=False)
    monkeypatch.setattr(upload, "smbpath", types.SimpleNamespace(isdir=lambda unc, **kw: os.path.isdir(fake._l(unc))))
    monkeypatch.setattr(upload, "_set_basic_information", lambda *a, **k: None)
    cl = SMBClient("srv", "share", "u", "p")
    cl._connected = True
    cl.base = base
    (base / "proj").mkdir()
    return cl


@pytest.fixture
def src(tmp_path):
    f = tmp_path / "new.txt"
    f.write_bytes(b"new")
    return str(f)


def test_目标仍是确认过的那一版_覆盖成功(c, src):
    (c.base / "proj/a.txt").write_bytes(b"old")
    got = c.upload_if_unchanged(src, "proj/a.txt", project_root="proj", expected_sha256=sha(b"old"))
    assert got["success"] and (c.base / "proj/a.txt").read_bytes() == b"new"


def test_目标被改过_不覆盖_回conflict_临时文件不残留(c, src):
    (c.base / "proj/a.txt").write_bytes(b"someone else")
    got = c.upload_if_unchanged(src, "proj/a.txt", project_root="proj", expected_sha256=sha(b"old"))
    assert got["success"] is False and got["conflict"] is True
    assert (c.base / "proj/a.txt").read_bytes() == b"someone else"
    assert [p.name for p in (c.base / "proj").iterdir()] == ["a.txt"]


def test_目标被删了_也算变了(c, src):
    got = c.upload_if_unchanged(src, "proj/a.txt", project_root="proj", expected_sha256=sha(b"old"))
    assert got["success"] is False and got["conflict"] is True and not (c.base / "proj/a.txt").exists()


def test_路径不在项目内_拒绝(c, src):
    with pytest.raises(ValueError):
        c.upload_if_unchanged(src, "other/a.txt", project_root="proj", expected_sha256=sha(b"old"))
