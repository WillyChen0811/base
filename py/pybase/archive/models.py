"""查目录和定目标之间的数据。路径均为 SMB 共享内相对路径。"""

from dataclasses import dataclass, field
from typing import Literal

Place = Literal["working", "working_personal", "vault"]
Presence = Literal["present", "missing", "unknown"]
PLACES = ("working", "working_personal", "vault")


@dataclass(frozen=True)
class Root:
    id: str
    path: str
    place: Place
    order: int = 0
    scan_depth: int = 1


@dataclass(frozen=True)
class Candidate:
    id: str
    path: str
    root_id: str
    place: Place
    status: Literal["project", "pending"]
    presence: Presence = "unknown"
    source: Literal["cache", "registered", "first_level"] = "cache"
    verification: str = ""


@dataclass(frozen=True)
class RootCheck:
    listing: Literal["checked", "empty", "failed", "not_checked"] = "not_checked"
    deeper_covered: bool = False
    truncated: bool = False
    unverified: bool = False
    limited: bool = False


@dataclass(frozen=True)
class LookupResult:
    roots: tuple[Root, ...]
    candidates: tuple[Candidate, ...] = ()
    root_checks: dict[str, RootCheck] = field(default_factory=dict)
    index_time: str | None = None
    requests: int = 0
    warnings: tuple[str, ...] = ()
    cache_hits: int = 0

    @property
    def candidates_by_place(self) -> dict[Place, tuple[Candidate, ...]]:
        return {place: tuple(c for c in self.candidates if c.place == place and c.presence != "missing")
                for place in PLACES}


@dataclass(frozen=True)
class TargetDecision:
    action: Literal["sync", "create", "fork", "choose", "blocked"]
    reason: str = ""
    target_id: str | None = None
    create_roots: tuple[Root, ...] = ()
    candidates_by_place: dict[Place, tuple[Candidate, ...]] = field(default_factory=dict)
    compare_ids: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    requires_confirmation: bool = False


def norm_path(path: str | None) -> str:
    return "/".join(part for part in (path or "").replace("\\", "/").split("/") if part and part != ".")


def root_for(path: str, roots: tuple[Root, ...], *, include_root: bool = False) -> Root | None:
    return max((root for root in roots
                if (include_root and path == root.path) or path.startswith(root.path + "/")),
               key=lambda root: len(root.path), default=None)
