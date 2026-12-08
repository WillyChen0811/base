from dataclasses import replace

import pytest

from pybase.archive import (
    CacheRead, Candidate, LookupPolicy, MemoryDirectoryCache, Root, decide_target, folder_name, lookup_project,
)

NEW, OLD = "260403J0522", "CCICXMST202605022"
PUBLIC = Root("public", "在办", "working")
PERSONAL = Root("personal", "在办/个人", "working_personal", 1)
VAULT = Root("vault", "存档", "vault", 2)
ROOTS = (PUBLIC, PERSONAL, VAULT)
CODES = (NEW, OLD)


class FakeSMB:
    def __init__(self, *, listings=None, states=None):
        self.listings = listings or {}
        self.states = states or {}
        self.calls = []

    def list_dir(self, path):
        self.calls.append(("list_dir", path))
        entries = self.listings.get(path, ())
        if isinstance(entries, Exception):
            raise entries
        return [{"name": name, "is_dir": True} if isinstance(name, str) else name for name in entries]

    def exists(self, path):
        self.calls.append(("exists", path))
        state = self.states[path]
        if isinstance(state, Exception):
            raise state
        return state


def cached(path, root=PUBLIC, status="project", source="cache"):
    return Candidate(path, path, root.id, root.place, status, "present", source)


def cache_with(read, roots=ROOTS):
    return MemoryDirectoryCache(snapshots={("test", roots): read})


@pytest.mark.parametrize(("present", "action", "target", "create", "confirm"), [
    ((0, 0, 0), "create", None, PUBLIC, False),
    ((0, 0, 1), "create", None, PERSONAL, False),
    ((0, 1, 0), "sync", PERSONAL, None, True),
    ((0, 1, 1), "sync", PERSONAL, None, False),
    ((1, 0, 0), "sync", PUBLIC, None, False),
    ((1, 0, 1), "sync", PUBLIC, None, False),
    ((1, 1, 0), "fork", PERSONAL, None, True),
    ((1, 1, 1), "fork", PERSONAL, None, True),
])
def test_three_places(present, action, target, create, confirm):
    smb = FakeSMB(listings={root.path: [f"{NEW} 项目"] for root, yes in zip(ROOTS, present) if yes})
    lookup = lookup_project(CODES, ROOTS, MemoryDirectoryCache(), smb, policy="three_place")
    result = decide_target(lookup, policy="three_place")
    assert result.action == action
    assert result.target_id == (f"{target.path}/{NEW} 项目" if target else None)
    assert result.create_roots == ((create,) if create else ())
    assert result.requires_confirmation == confirm
    assert result.compare_ids == (tuple(f"{r.path}/{NEW} 项目" for r in ROOTS[:2]) if action == "fork" else ())
    assert smb.calls == [("list_dir", root.path) for root in ROOTS]
    assert lookup.requests == len(smb.calls)


def test_overlapping_roots_coverage_and_bounded_point_checks():
    roots = (replace(PUBLIC, scan_depth=3), PERSONAL, VAULT)
    duplicate = replace(PUBLIC, id="duplicate", path="/在办/", order=8)
    immediate = f"在办/个人/{OLD} 名称"
    deep = f"在办/年度/{NEW} 样例"
    limited = f"在办/年度/{NEW} 副本"
    missing = f"在办/{NEW} 已删"
    cache = cache_with(CacheRead(candidates=(cached(immediate), cached(deep), cached(limited), cached(missing)),
                                covered_roots=frozenset({"public"})), roots)
    smb = FakeSMB(listings={PUBLIC.path: ["个人", "年度"], PERSONAL.path: [f"{OLD} 名称"]}, states={deep: True})

    lookup = lookup_project(CODES, (*roots, duplicate), cache, smb, policy=LookupPolicy("three_place", 1))

    assert smb.calls == [("list_dir", root.path) for root in roots] + [("exists", deep)]
    assert lookup.requests == 4 and lookup.root_checks["public"].limited
    assert [c.path for c in lookup.candidates_by_place["working_personal"]] == [immediate]
    assert {c.path: c.presence for c in lookup.candidates} == {
        immediate: "present", deep: "present", limited: "unknown", missing: "missing",
    }
    assert [(e.action, e.candidate.path) for _, e in cache.events] == [
        ("confirmed", immediate), ("confirmed", deep), ("removed", missing),
    ]
    assert decide_target(lookup, policy="three_place").action == "choose"


@pytest.mark.parametrize("state", [None, PermissionError("无权限")])
def test_unreadable_known_paths_and_root_are_unknown(state):
    path = f"{VAULT.path}/历史/{OLD} 存档"
    cache = cache_with(CacheRead(candidates=(cached(path, VAULT),)))
    smb = FakeSMB(listings={VAULT.path: PermissionError("无权限")}, states={path: state})
    lookup = lookup_project(CODES, ROOTS, cache, smb, policy="three_place")

    assert lookup.root_checks["vault"].listing == "failed"
    assert lookup.root_checks["vault"].unverified
    assert lookup.candidates[0].presence == "unknown"
    assert not cache.events
    assert decide_target(lookup, policy="three_place").action == "blocked"


def test_first_level_name_boundaries_pending_and_no_descent():
    smb = FakeSMB(listings={
        PUBLIC.path: [f"补充 {NEW} 材料", f"{NEW}_疑似", f"1{NEW}", f"{NEW}9", f"{NEW}X", "年度",
                      {"name": f"{NEW} 文件", "is_dir": False}],
        PERSONAL.path: [f"{NEW}-项目"],
        VAULT.path: ["ccic xmst 202605 022 存档", f"{OLD}-25", f"{OLD}、25", f"{OLD}-送审"],
    })
    cache = MemoryDirectoryCache()
    lookup = lookup_project(CODES, ROOTS, cache, smb, policy="three_place")

    assert [(c.path.split("/")[-1], c.status) for c in lookup.candidates] == [
        (f"{NEW}_疑似", "pending"), (f"补充 {NEW} 材料", "pending"), (f"{NEW}-项目", "project"),
        (f"{OLD}-送审", "pending"), ("ccic xmst 202605 022 存档", "project"),
    ]
    assert [e.action for _, e in cache.events] == ["discovered"] * 5
    assert smb.calls == [("list_dir", root.path) for root in ROOTS]
    assert decide_target(lookup, policy="three_place").action == "choose"


def test_multiple_candidates_keep_both_sides_of_fork():
    smb = FakeSMB(listings={PUBLIC.path: [f"{NEW} 甲", f"{NEW} 乙"], PERSONAL.path: [f"{NEW} 丙"]})
    lookup = lookup_project(CODES, ROOTS, MemoryDirectoryCache(), smb, policy="three_place")
    result = decide_target(lookup, policy="three_place")
    assert result.action == "choose" and result.target_id is None
    assert len(result.compare_ids) == 3
    assert result.candidates_by_place == lookup.candidates_by_place


@pytest.mark.parametrize("truncated", [False, True])
@pytest.mark.parametrize(("present", "action"), [
    ((), "blocked"), ((PUBLIC,), "sync"), ((PERSONAL,), "sync"), ((PUBLIC, PERSONAL), "fork"),
])
def test_incomplete_index_blocks_creation_only(truncated, present, action):
    roots = (replace(PUBLIC, scan_depth=1 if truncated else 2), PERSONAL, VAULT)
    cache = cache_with(CacheRead(truncated_roots=frozenset({"public"}) if truncated else frozenset()), roots)
    smb = FakeSMB(listings={root.path: [f"{NEW} 项目"] for root in present})
    lookup = lookup_project(CODES, roots, cache, smb, policy="three_place")
    result = decide_target(lookup, policy="three_place")

    assert result.action == action
    assert sum("刷新索引" in warning for warning in result.warnings) == 1
    if present:
        assert result.target_id == f"{present[-1].path}/{NEW} 项目"
    else:
        assert "刷新索引" in result.reason
        assert not result.create_roots


@pytest.mark.parametrize(("missing", "present", "action", "label"), [
    (PERSONAL, (), "create", "个人在办"),
    (VAULT, (), "create", "存档"),
    (PERSONAL, (PUBLIC, VAULT), "sync", "个人在办"),
    (VAULT, (PERSONAL,), "sync", "存档"),
    (PERSONAL, (VAULT,), "blocked", "个人在办"),
    (PUBLIC, (), "blocked", "公共在办"),
])
def test_unconfigured_root_blocks_only_when_needed_for_creation(missing, present, action, label):
    roots = tuple(root for root in ROOTS if root != missing)
    smb = FakeSMB(listings={root.path: [f"{NEW} 项目"] for root in present})
    lookup = lookup_project(CODES, roots, MemoryDirectoryCache(), smb, policy="three_place")
    result = decide_target(lookup, policy="three_place")

    assert result.action == action
    assert result.warnings == (f"未配置{label}根目录，按无项目处理",)
    if action == "blocked":
        assert f"先配置{label}根目录" in result.reason
        assert not result.create_roots
    elif action == "create":
        assert result.create_roots == (PUBLIC,)
    else:
        assert result.target_id == f"{present[0].path}/{NEW} 项目"


def test_unreadable_root_still_requires_target_confirmation():
    smb = FakeSMB(listings={PUBLIC.path: [f"{NEW} 项目"], PERSONAL.path: PermissionError("无权限")})
    lookup = lookup_project(CODES, ROOTS, MemoryDirectoryCache(), smb, policy="three_place")
    result = decide_target(lookup, policy="three_place")
    assert result.action == "choose"
    assert result.target_id is None


def test_multiple_public_roots_offer_root_selection():
    second = Root("other", "另一个在办", "working", 9)
    lookup = lookup_project(CODES, (*ROOTS, second), MemoryDirectoryCache(), FakeSMB(), policy="three_place")
    result = decide_target(lookup, policy="three_place")
    assert result.action == "choose" and result.create_roots == (PUBLIC, second)


def test_new_registration_is_point_checked():
    path = f"{PERSONAL.path}/年度/已登记"
    cache = cache_with(CacheRead(registered=(cached(path, PERSONAL, "pending", "registered"),)))
    smb = FakeSMB(states={path: True})
    lookup = lookup_project(CODES, ROOTS, cache, smb, policy="three_place")
    assert smb.calls[-1] == ("exists", path)
    assert lookup.candidates[0].presence == "present"
    assert decide_target(lookup, policy="three_place").action == "blocked"


def test_compat_cache_then_parent_and_extra_registered_check():
    a, b = [f"{PUBLIC.path}/{NEW} {name}" for name in ("样例", "副本")]
    fresh = f"{PERSONAL.path}/{NEW} 新"
    preset = {"kind": "existing", "path": fresh, "root": PERSONAL.path}
    cache = cache_with(CacheRead(candidates=(cached(a), cached(b))))
    smb = FakeSMB(states={a: None, fresh: True}, listings={PUBLIC.path: PermissionError()})
    lookup = lookup_project(CODES, ROOTS, cache, smb, policy=LookupPolicy("websubmit_compat", 1), preset=preset)

    assert smb.calls == [("exists", a), ("list_dir", PUBLIC.path), ("exists", fresh)]
    assert [c.presence for c in lookup.candidates] == ["present", "unknown", "unknown"]
    assert not cache.events
    assert decide_target(lookup, policy="websubmit_compat", preset=preset).target_id == fresh


def test_compat_off_index_unknown_preset_blocks():
    path = f"{PUBLIC.path}/{NEW} 预设"
    preset = {"kind": "existing", "path": path, "root": PUBLIC.path}
    smb = FakeSMB(states={path: None})
    lookup = lookup_project(CODES, ROOTS, MemoryDirectoryCache(), smb, policy="websubmit_compat", preset=preset)
    assert smb.calls == [("exists", path)]
    assert decide_target(lookup, policy="websubmit_compat", preset=preset).action == "blocked"


@pytest.mark.parametrize("short", ["  项目A1  ", "aBc1234", "𠮷", "7", "\t 〇\n"])
def test_folder_name(short):
    assert folder_name(f" {NEW} ", short) == f"{NEW} {short.strip()}"


@pytest.mark.parametrize("short", ["", "  ", "八个汉字肯定超了", "12345678", "A B", "甲/乙", "é", "é", "Ａ１", "🙂", None])
def test_invalid_short_names(short):
    with pytest.raises(ValueError, match="项目简称"):
        folder_name(NEW, short)


@pytest.mark.parametrize("code", ["", "..", "a/b", "a\\b", "A\x00B"])
def test_invalid_code(code):
    with pytest.raises(ValueError, match="项目编号"):
        folder_name(code, "简称")
