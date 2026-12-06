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


def test_migrate_single_chat_keeps_old_rows_timestamps_and_duplicates(wd):
    picks.add(wd, "message", chat="wxid_a", local_id=12, note="第一份备注")
    picks.add(wd, "message", chat="wxid_a", local_id=12, note="第二份备注")
    picks.add(wd, "file", file_path="msg/file/one.docx")
    picks.add(wd, "chat", chat="wxid_a")
    old = picks.list(wd)
    with sqlite3.connect(picks.picks_path(wd)) as conn:
        conn.execute("DROP TABLE pick_seq")  # 最早的扁平库没有独立发号表

    group, = picks.list_groups(wd)
    assert (group["gid"], group["name"], group["chat_username"], group["count"]) == (1, "分享1", "wxid_a", 4)
    assert picks.list_members(wd, 1) == [
        {key: row[key] for key in ("kind", "local_id", "file_path", "note", "added_at")} for row in old
    ]
    assert picks.list_groups(wd) == [group]
    assert picks.add_member(wd, 1, "message", local_id=12)
    assert picks.list_groups(wd)[0]["count"] == 4
    assert picks.rename_group(wd, 1, "  项目文件  ")
    assert picks.list_groups(wd)[0]["name"] == "项目文件"
    assert picks.delete_group(wd, 1)
    assert picks.list_groups(wd) == []
    with sqlite3.connect(picks.picks_path(wd)) as conn:
        assert conn.execute("SELECT count(*) FROM pick_member").fetchone() == (0,)
    assert picks.create_group(wd, "wxid_a") == {"gid": 2, "name": "分享2", "chat_username": "wxid_a"}


def test_migrate_multiple_chats_and_match_legacy_attachment_paths(wd):
    picks.add(wd, "chat", chat="one")
    picks.add(wd, "file", file_path="media/two")
    picks.add(wd, "message", chat="two", local_id=5)
    picks.add(wd, "file", file_path="media/unknown")
    with sqlite3.connect(os.path.join(wd, "archive.sqlite")) as db:
        db.execute("CREATE TABLE messages (chat TEXT, media_path TEXT)")
        db.execute("INSERT INTO messages VALUES ('two', 'media/two')")
    assert [(g["name"], g["chat_username"], g["count"]) for g in picks.list_groups(wd)] == [
        ("分享1", "one", 1), ("分享2", "two", 2), ("分享3", "", 1),
    ]
    assert picks.list_members(wd, 2)[0]["file_path"] == "media/two"
    assert picks.list_members(wd, 3)[0]["file_path"] == "media/unknown"


def test_members_are_scoped_to_the_group_and_legacy_routes_stay_consistent(wd):
    legacy = picks.add(wd, "chat", chat="one")
    gid = picks.list_groups(wd)[0]["gid"]
    other = picks.create_group(wd, "two", "  自选名称  ")
    assert other["name"] == "自选名称"
    for current in (gid, other["gid"]):
        assert picks.add_member(wd, current, "message", local_id=1)
    assert picks.remove_member(wd, gid, "message", local_id=1)
    assert not picks.remove_member(wd, gid, "message", local_id=1)
    assert picks.list_members(wd, other["gid"])[0]["local_id"] == 1
    assert picks.remove_member(wd, gid, "chat")
    assert picks.get(wd, legacy) is None
    handle = picks.add(wd, "file", chat="one", file_path="media/one")
    assert picks.list_members(wd, gid)[0]["file_path"] == "media/one"
    assert picks.remove(wd, handle)
    assert picks.list_members(wd, gid) == []


def test_invalid_group_and_member_inputs(wd):
    gid = picks.create_group(wd, "one")["gid"]
    for name in (" ", "x" * 101, None):
        with pytest.raises(ValueError):
            picks.rename_group(wd, gid, name)
    with pytest.raises(ValueError):
        picks.create_group(wd, " ")
    for kind, args in [("bad", {}), ("message", {}), ("message", {"local_id": True}), ("file", {"file_path": " "})]:
        for operation in (picks.add_member, picks.remove_member):
            with pytest.raises(ValueError):
                operation(wd, gid, kind, **args)
    for operation, args in [(picks.add_member, ("chat",)), (picks.remove_member, ("chat",)),
                            (picks.list_members, ()), (picks.rename_group, ("新名字",)), (picks.delete_group, ())]:
        with pytest.raises(ValueError):
            operation(wd, 999, *args)


def test_concurrent_migration_numbering_and_member_add(wd):
    from concurrent.futures import ThreadPoolExecutor

    picks.add(wd, "chat", chat="one")
    with ThreadPoolExecutor(max_workers=8) as pool:
        future_gids = [pool.submit(picks.create_group, wd, "two") for _ in range(12)]
        assert sorted(f.result()["gid"] for f in future_gids) == list(range(2, 14))
        future_adds = [pool.submit(picks.add_member, wd, 1, "message", 1) for _ in range(12)]
        assert all(f.result() for f in future_adds)
    assert [(row["kind"], row["local_id"]) for row in picks.list_members(wd, 1)] == [("chat", None), ("message", 1)]
