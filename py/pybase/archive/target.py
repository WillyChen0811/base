"""根据查找结果选上传目标。这里不读缓存、文件系统或 SMB。"""

import unicodedata
from typing import Mapping

from .lookup import PolicyName
from .models import PLACES, Candidate, LookupResult, TargetDecision, norm_path, root_for

PRESET_UNREADABLE = "这次读不到登记的传档目录在不在，没法定传档目标，请稍后再试"


def folder_name(code: str, short_name: str) -> str:
    """新目录名为「编号 空格 简称」。"""
    code = code.strip() if isinstance(code, str) else ""
    if (not code or code in (".", "..") or any(c in '<>:"/\\|?*' or ord(c) < 32 for c in code)):
        raise ValueError("项目编号为空或包含目录名不允许的字符")
    name = short_name.strip() if isinstance(short_name, str) else ""
    if not 1 <= len(name) <= 7 or not all(
        (c.isascii() and c.isalnum()) or c == "〇"
        or unicodedata.name(c, "").startswith(("CJK UNIFIED IDEOGRAPH-", "CJK COMPATIBILITY IDEOGRAPH-"))
        for c in name
    ):
        raise ValueError("项目简称须为 1–7 个字符，只能使用汉字、英文字母或数字")
    return f"{code} {name}"


def _sure(candidate: Candidate) -> bool:
    return candidate.status == "project" and candidate.presence == "present"


def _compat(lookup: LookupResult, preset: Mapping) -> TargetDecision:
    found = [c for c in lookup.candidates if c.presence != "missing"]
    kind = preset.get("kind")
    old = preset.get("path") if kind == "existing" else ""
    root = root_for(norm_path(preset.get("root")), lookup.roots, include_root=True)
    want_personal = kind in ("existing", "new") and root and root.place == "working_personal"
    place = "working_personal" if want_personal else "working"
    same = tuple(c for c in found if c.place == place)
    group = lookup.candidates_by_place
    if old:
        if any(c.path == norm_path(old) and c.source == "registered" and c.presence == "unknown" for c in found):
            return TargetDecision("blocked", PRESET_UNREADABLE, candidates_by_place=group, warnings=lookup.warnings)
        hit = next((c for c in found if c.path == old), None)
        if hit:
            return TargetDecision("sync", target_id=hit.id, candidates_by_place=group, warnings=lookup.warnings)

    lead = f"原目录 {old} 在服务器上已找不到，" if old else ""
    if len(same) == 1 and (_sure(same[0]) or
                           (same[0].status == "project" and same[0].verification == "parent_unreadable")):
        pick = same[0]
        notice = f"{lead}改用找到的 {pick.path}" if old else f"服务器上已有 {pick.path}，传到这里"
        return TargetDecision("sync", notice, pick.id, candidates_by_place=group, warnings=lookup.warnings)

    if same:
        label = "个人在办" if want_personal else "公共在办"
        why = (f"服务器上同类（{label}）的目录有 {len(same)} 个" if len(same) > 1 else
               f"服务器上找到一个同类（{label}）的目录，但还没判定是不是项目夹（或没核实到还在）")
        group = {p: same if p == place else () for p in PLACES}
        return TargetDecision("choose", f"{lead}{why}，请选一个传档目标",
                              candidates_by_place=group, warnings=lookup.warnings)

    notice = f"{lead}也没找到同名目录，请确认新建位置" if old else preset.get("note", "") if kind == "new" else ""
    return TargetDecision("create", notice, create_roots=(root,) if root and root.place != "vault" else (),
                          candidates_by_place=group, warnings=lookup.warnings)


def decide_target(lookup: LookupResult, *, policy: PolicyName, preset: Mapping | None = None) -> TargetDecision:
    if policy == "websubmit_compat":
        return _compat(lookup, preset or {})
    if policy != "three_place":
        raise ValueError("传档目标策略无效")

    groups = lookup.candidates_by_place
    public, personal, vault = (groups[place] for place in PLACES)
    sure = {place: tuple(c for c in group if _sure(c)) for place, group in groups.items()}
    compare_ids = tuple(c.id for place in PLACES[:2] for c in sure[place]) if all(sure[p] for p in PLACES[:2]) else ()
    warnings = lookup.warnings
    missing_places = set(PLACES) - {root.place for root in lookup.roots}
    if missing_places:
        warnings += ("公、个、档的根目录配置不全，请检查传档设置",)
    incomplete = missing_places or any(
        not (check and check.listing in ("checked", "empty") and check.deeper_covered and not check.truncated)
        for check in (lookup.root_checks.get(root.id) for root in lookup.roots)
    )
    fields = dict(candidates_by_place=groups, warnings=warnings, compare_ids=compare_ids)
    if any(len(group) > 1 for group in groups.values()) or any(
        not _sure(c) for group in groups.values() for c in group
    ) or incomplete:
        writable = sure["working"] or sure["working_personal"]
        if writable:
            return TargetDecision("choose", "传档位置有多个候选或尚未核实完，请人工确认目标", **fields)
        return TargetDecision("blocked", "没有可确认的在办目录，请先核实候选或刷新索引", **fields)

    if public and personal:
        return TargetDecision("fork", "公共和个人在办各有一份，默认传个人，请先比对文件并确认",
                              target_id=personal[0].id, requires_confirmation=True, **fields)
    if public:
        return TargetDecision("sync", "同步公共在办", target_id=public[0].id, **fields)
    if personal:
        reason = "同步个人在办" if vault else "只有个人在办有项目，属于特殊情况，请确认后同步"
        return TargetDecision("sync", reason, target_id=personal[0].id,
                              requires_confirmation=not vault, **fields)

    place = "working_personal" if vault else "working"
    roots = tuple(root for root in lookup.roots if root.place == place)
    if len(roots) > 1:
        return TargetDecision("choose", "请选一个根目录新建项目", create_roots=roots, **fields)
    return TargetDecision("create", "在个人在办新建" if vault else "在公共在办新建", create_roots=roots, **fields)
