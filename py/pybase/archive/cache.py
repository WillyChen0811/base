"""宿主提供缓存快照和核实结果回写，按服务器与配置根隔离。"""

from dataclasses import dataclass, field, replace
from typing import Literal, Protocol

from .models import Candidate, Root

ServerKey = str | int


@dataclass(frozen=True)
class CacheRead:
    candidates: tuple[Candidate, ...] = ()
    registered: tuple[Candidate, ...] = ()
    index_time: str | None = None
    # 已覆盖本次查询所需的根下深层范围。首层由 SMB 重新读取。
    covered_roots: frozenset[str] = frozenset()
    truncated_roots: frozenset[str] = frozenset()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class VerificationEvent:
    action: Literal["confirmed", "removed", "discovered"]
    candidate: Candidate


class DirectoryCache(Protocol):
    server_key: ServerKey

    def read(self, server_key: ServerKey, codes: tuple[str, ...], roots: tuple[Root, ...]) -> CacheRead: ...

    def apply_verification(self, server_key: ServerKey, events: tuple[VerificationEvent, ...]) -> None: ...


@dataclass
class MemoryDirectoryCache:
    """按服务器和完整根配置保存测试用快照，记录回写供断言。"""

    server_key: ServerKey = "test"
    snapshots: dict[tuple[ServerKey, tuple[Root, ...]], CacheRead] = field(default_factory=dict)
    events: list[tuple[ServerKey, VerificationEvent]] = field(default_factory=list)

    def read(self, server_key: ServerKey, codes: tuple[str, ...], roots: tuple[Root, ...]) -> CacheRead:
        return self.snapshots.setdefault((server_key, roots), CacheRead())

    def apply_verification(self, server_key: ServerKey, events: tuple[VerificationEvent, ...]) -> None:
        self.events.extend((server_key, event) for event in events)
        for key, snapshot in self.snapshots.items():
            saved_server, roots = key
            if saved_server != server_key:
                continue
            root_ids = {root.id for root in roots}
            candidates = {c.path: c for c in snapshot.candidates}
            registered = {c.path: c for c in snapshot.registered}
            for event in events:
                hit = event.candidate
                if hit.root_id not in root_ids:
                    continue
                if event.action == "removed":
                    candidates.pop(hit.path, None)
                    registered.pop(hit.path, None)
                elif hit.source == "registered":
                    registered[hit.path] = hit
                else:
                    candidates[hit.path] = replace(hit, source="cache")
            self.snapshots[key] = replace(snapshot, candidates=tuple(candidates.values()),
                                          registered=tuple(registered.values()))
