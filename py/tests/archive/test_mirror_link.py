import json
import os

import pytest

from pybase.archive.mirror_link import is_mirrored_link, read_dir_pair


@pytest.fixture
def dirs(tmp_path):
    work, sync = tmp_path / "work", tmp_path / "sync"
    for d in (work / "2026", sync / "2026" / "a", sync / "2025", sync / "x" / "y" / "z", work / "x" / "y"):
        d.mkdir(parents=True)
    return work, sync


def ok(p, dirs, **kw):
    kw.setdefault("max_depth", 2)
    return is_mirrored_link(p, str(dirs[0]), str(dirs[1]), **kw)


def test_mirrored_only(dirs):
    work, sync = dirs
    good, wrong, deep, year = work / "2026" / "a", work / "b", work / "x" / "y" / "z", work / "2025"
    os.symlink(sync / "2026" / "a", good)
    os.symlink(sync / "2026" / "a", wrong)
    os.symlink(sync / "x" / "y" / "z", deep)
    os.symlink(sync / "2025", year)
    assert ok(good, dirs)
    assert not ok(wrong, dirs)                              # 相对位置不对应
    assert not ok(work / "2026", dirs)                      # 不是链接
    assert not ok(deep, dirs) and ok(deep, dirs, max_depth=3)
    assert ok(year, dirs) and not ok(year, dirs, reject_name=str.isdigit)
    assert not is_mirrored_link(good, None, str(sync), max_depth=2)


def test_indirect_relative_and_missing_target(dirs):
    work, sync = dirs
    os.symlink(sync / "2026" / "a", sync / "2026" / "c")
    os.symlink(sync / "2026" / "c", work / "2026" / "c")    # 二级链接
    os.symlink(os.path.relpath(sync / "2025", work), work / "2025")   # 相对路径
    os.symlink(sync / "gone", work / "gone")
    assert not any(ok(work / n, dirs) for n in ("2026/c", "2025", "gone"))


def test_read_dir_pair(tmp_path):
    f = tmp_path / "s.json"
    assert read_dir_pair(str(f), "w", "s") == (None, None)
    f.write_text(json.dumps({"w": str(tmp_path / "w"), "s": "~/s"}))
    assert read_dir_pair(str(f), "w", "s") == (str(tmp_path / "w"), os.path.expanduser("~/s"))
    assert read_dir_pair(str(f), "w", "no") == (None, None)
    f.write_text("坏的")
    assert read_dir_pair(str(f), "w", "s") == (None, None)
