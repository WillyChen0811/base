"""pybase.wechat.picks：账号级短序号清单（w1、w2…）。全部在临时目录里，不碰真备份。"""
import os
import sqlite3

import pytest

from pybase import wechat
from pybase.wechat import picks


@pytest.fixture
def wd(tmp_path):
    """账号备份目录：不预先建，add / clear 要能自动建。"""
    return str(tmp_path / "Willy2011_0b0e")


# ---------------------------------------------------------------- 建库建表
def test_list_and_get_without_db_are_empty(wd):
    assert picks.list(wd) == [] and picks.get(wd, "w1") is None
    assert picks.remove(wd, "w1") is False
    assert not os.path.exists(picks.picks_path(wd))          # 只读接口不建库


def test_add_creates_db_and_table(wd):
    assert not os.path.isdir(wd)
    h = picks.add(wd, "chat", chat="wxid_a", note="老同事")
    assert h == "w1"
    assert os.path.isfile(picks.picks_path(wd))
    row = picks.get(wd, "w1")
    assert row["kind"] == "chat" and row["chat"] == "wxid_a" and row["local_id"] is None
    assert row["file_path"] is None and row["note"] == "老同事" and row["added_at"] > 0


def test_clear_creates_db(wd):
    picks.clear(wd)
    assert os.path.isfile(picks.picks_path(wd)) and picks.list(wd) == []


# ---------------------------------------------------------------- 序号
def test_add_numbers_from_one_and_never_reuses(wd):
    assert picks.add(wd, "chat", chat="a") == "w1"
    assert picks.add(wd, "message", chat="a", local_id=3) == "w2"
    assert picks.add(wd, "file", file_path="/m/1.jpg") == "w3"
    assert picks.remove(wd, "w2") is True
    assert picks.add(wd, "chat", chat="b") == "w4"           # 删掉 w2 也不复用，接着最大号排
    assert picks.remove(wd, "w4") is True                    # 删掉当前最高号……
    assert picks.add(wd, "chat", chat="c") == "w5"           # ……再加也不回退到 w4（单调，旧引用不会指到别的东西）


def test_bad_kind_raises(wd):
    with pytest.raises(ValueError):
        picks.add(wd, "todo")


# ---------------------------------------------------------------- 读
def test_list_ordered_by_added_at(wd):
    picks.add(wd, "chat", chat="a")
    picks.add(wd, "message", chat="a", local_id=1)
    picks.add(wd, "file", file_path="/m/1.jpg", note="第一张")
    rows = picks.list(wd)
    assert [r["handle"] for r in rows] == ["w1", "w2", "w3"]
    assert rows[2]["note"] == "第一张" and rows[2]["kind"] == "file"


def test_get_missing_handle(wd):
    picks.add(wd, "chat", chat="a")
    assert picks.get(wd, "w9") is None


def test_remove_returns_bool(wd):
    picks.add(wd, "chat", chat="a")
    assert picks.remove(wd, "w1") is True
    assert picks.remove(wd, "w1") is False                   # 再删一次不算数
    assert picks.list(wd) == []


def test_clear_empties(wd):
    picks.add(wd, "chat", chat="a")
    picks.add(wd, "file", file_path="/m/1.jpg")
    picks.clear(wd)
    assert picks.list(wd) == [] and picks.get(wd, "w1") is None


def test_file_is_plain_sqlite(wd):
    """清单库里就是明文表（只有指针，没有聊天内容，不需要加密）。"""
    picks.add(wd, "message", chat="a", local_id=7, note="要引用的那条")
    conn = sqlite3.connect(picks.picks_path(wd))
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(picks)")}
        assert cols == {"handle", "kind", "chat", "local_id", "file_path", "note", "added_at"}
    finally:
        conn.close()


# ---------------------------------------------------------------- 包级登记
def test_registered_in_package():
    assert wechat.picks is picks
    assert wechat.__getattr__("picks") is picks
