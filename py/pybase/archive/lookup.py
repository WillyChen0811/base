"""查缓存、根第一层和已知候选。现场读取只使用 SMB 客户端的只读接口。"""

import re
from dataclasses import dataclass, replace
from typing import Iterable, Literal, Mapping, Protocol

from .cache import DirectoryCache, VerificationEvent
from .models import Candidate, LookupResult, Root, RootCheck, norm_path, root_for

PolicyName = Literal["three_place", "websubmit_compat"]


@dataclass(frozen=True)
class LookupPolicy:
    name: PolicyName
    verify_limit: int = 10
    working_only: bool = True


class DirectoryReader(Protocol):
    def exists(self, path: str) -> bool | None: ...

    def list_dir(self, path: str) -> list[dict]: ...


def _name_status(name: str, code_pattern: re.Pattern) -> str | None:
    name = name.strip()
    match = code_pattern.search(name)
    if not match:
        return None
    tail = name[match.end():]
    if match.start() == 0:
        code = re.sub(r"\s", "", match[0])
        old = not code[0].isdigit()
        if old:
            end = re.fullmatch(r"\s*[-–—]\s*(\d{2,4})(?:\s*[-–—].*)?", tail)
            digits = re.search(r"\d+$", code)
            if end and digits and len(end[1]) <= len(digits[0]) and int(end[1]) > int(digits[0][-len(end[1]):]):
                return None
            if re.match(r"\s*[、，,]\s*(?:[A-Za-z]+)?\d", tail):
                return None
        if not tail or tail[0].isspace():
            return "project"
        if tail[0] in "-–—" and not old:
            return "project"
    return "pending"


def _code_pattern(codes: tuple[str, ...]) -> re.Pattern:
    # 编号由宿主提供（含别名）。允许旧目录里的编号分段空白，保留数字和字母边界。
    patterns = []
    for code in codes:
        old = re.fullmatch(r"(CCIC)\s*([A-Z]{0,5})\s*(\d{6})\s*(\d{2,})", code, re.IGNORECASE)
        patterns.append(r"\s?".join(map(re.escape, filter(None, old.groups()))) if old else re.escape(code))
    return re.compile(r"(?<![A-Za-z0-9])(?:" + "|".join(patterns) + r")(?![A-Za-z0-9])", re.IGNORECASE)


def _normalize_roots(roots: Iterable[Root]) -> tuple[Root, ...]:
    unique = {}
    for root in sorted(roots, key=lambda root: root.order):
        path = norm_path(root.path)
        if path and ".." not in path.split("/"):
            unique.setdefault(path, replace(root, path=path))
    return tuple(unique.values())


def _known_candidates(read, roots, settings, preset, pattern):
    compat = settings.name == "websubmit_compat"
    by_path = {}
    registered = () if compat else tuple(replace(hit, source="registered") for hit in read.registered)
    for hit in (*read.candidates, *registered):
        path = norm_path(hit.path)
        root = root_for(path, roots)
        if (root is None or ".." in path.split("/") or (not compat and any(path == r.path for r in roots))
                or (compat and settings.working_only and root.place == "vault")):
            continue
        by_path.setdefault(path, replace(hit, path=path, root_id=root.id, place=root.place, presence="unknown",
                                         verification=""))
    if compat:
        if any(c.status == "project" for c in by_path.values()):
            by_path = {p: c for p, c in by_path.items() if c.status == "project"}
        paths = set(by_path)
        by_path = {p: c for p, c in by_path.items()
                   if not any(other != p and p.startswith(other + "/") for other in paths)}
    want = norm_path(preset.get("path")) if preset.get("kind") == "existing" else ""
    root = root_for(want, roots)
    if (want and want not in by_path and root and ".." not in want.split("/")
            and ((compat and root.place != "vault") or (not compat and all(want != r.path for r in roots)))):
        status = "project" if compat else _name_status(want.rsplit("/", 1)[-1], pattern) or "pending"
        by_path[want] = Candidate(want, want, root.id, root.place,
                                  status, source="registered")
    return by_path


def lookup_project(codes: Iterable[str], roots: Iterable[Root], cache: DirectoryCache, smb: DirectoryReader,
                   *, policy: PolicyName | LookupPolicy, preset: Mapping | None = None) -> LookupResult:
    """查给定新旧编号。核实限额按候选计，requests 记录每次 SMB 调用。

    three_place 每个核心根列一次，已列到的直接子目录用该结果核实。
    websubmit_compat 保留按索引点查及 exists 不确定时的父目录回退，
    未进索引的已登记预设另保留一次点查。
    """
    settings = LookupPolicy(policy) if isinstance(policy, str) else policy
    if settings.name not in ("three_place", "websubmit_compat") or settings.verify_limit < 0:
        raise ValueError("传档查找策略或核实限额无效")
    roots = _normalize_roots(roots)
    codes = tuple(dict.fromkeys(code.strip() for code in codes or () if code and code.strip()))
    compat = settings.name == "websubmit_compat"
    if not roots or (not codes and not (compat and preset)):
        return LookupResult(roots, warnings=("还没有配置传档路径" if not roots else "没有项目编号",))

    try:
        read = cache.read(cache.server_key, codes, roots) if codes else CacheRead()
    except Exception:
        if compat:
            raise
        read = CacheRead(truncated_roots=frozenset(root.id for root in roots),
                         warnings=("读不到项目目录索引，请稍后重试",))
    pattern = _code_pattern(codes) if not compat else None
    known = _known_candidates(read, roots, settings, preset or {}, pattern)
    warnings = list(read.warnings)
    checks, listings, events = {}, {}, []
    requests = 0

    for root in roots:
        check = RootCheck(deeper_covered=root.scan_depth <= 1 or root.id in read.covered_roots,
                          truncated=root.id in read.truncated_roots)
        if not compat:
            requests += 1
            try:
                entries = smb.list_dir(root.path)
                listings[root.path] = {entry["name"] for entry in entries if entry["is_dir"]}
                check = replace(check, listing="checked" if entries else "empty")
            except Exception:
                check = replace(check, listing="failed")
                warnings.append(f"读不到根目录 {root.path} 的第一层")
            if not check.deeper_covered or check.truncated:
                warnings.append(f"{root.path} 的索引覆盖不完整，请先刷新索引")
        checks[root.id] = check

    verified, cache_hits = 0, 0
    hits = {}
    for path, hit in known.items():
        registered = hit.source == "registered"
        parent, _, name = path.rpartition("/")
        if pattern and not registered and not pattern.search(name):
            continue
        if not registered:
            cache_hits += 1
        reason = ""
        if parent in listings:
            state = name in listings[parent]
        elif verified >= settings.verify_limit and not (compat and registered):
            state, reason = None, "limit"
        else:
            verified += 1
            requests += 1
            try:
                state = smb.exists(path)
            except Exception:
                if compat:  # 旧 RPC 将连接错误交给调用方处理。
                    raise
                state = None
            if state is None and compat and not registered:
                requests += 1
                try:
                    state = any(e["is_dir"] and e["name"] == name for e in smb.list_dir(parent))
                except Exception:
                    reason = "parent_unreadable"
        presence = "present" if state is True else "missing" if state is False else "unknown"
        hit = replace(hit, presence=presence, verification=reason or ("unreadable" if state is None else ""))
        hits[path] = hit
        if state is None:
            check = checks[hit.root_id]
            checks[hit.root_id] = replace(check, unverified=True, limited=check.limited or reason == "limit")
        elif not (compat and registered):  # WebSubmit 的登记位置由宿主管理。
            event = VerificationEvent("confirmed" if state else "removed", hit)
            if compat and not state:  # 保留旧路径的逐条删除，后续连接异常不影响已确认的项。
                cache.apply_verification(cache.server_key, (event,))
            else:
                events.append(event)

    if not compat:
        for root in roots:
            for name in sorted(listings.get(root.path, ())):
                path = f"{root.path}/{name}"
                if path in hits or name in (".", "..") or "/" in name or "\\" in name:
                    continue
                if any(path == configured.path for configured in roots):
                    continue
                status = _name_status(name, pattern)
                if status:
                    hit = Candidate(path, path, root.id, root.place, status, "present", "first_level")
                    hits[path] = hit
                    events.append(VerificationEvent("discovered", hit))
    if events:
        cache.apply_verification(cache.server_key, tuple(events))
    # 未进索引的预设在旧 RPC 中排在命中列表最前。
    ordered = tuple(hits.values())
    if compat and ordered and ordered[-1].source == "registered":
        ordered = ordered[-1:] + ordered[:-1]
    return LookupResult(roots, ordered, checks, read.index_time, requests, tuple(warnings), cache_hits)
