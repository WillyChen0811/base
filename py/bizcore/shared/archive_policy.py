"""项目材料历史版本的路径保护规则。"""

from __future__ import annotations

import contextlib
import threading

from pybase.archive.paths import HISTORY_DIR, is_history_path, is_legacy_backup_path

# 放行标记（可重入计数），>0 表示当前线程正在做版本库内部维护。
# XXYI 的历史目录护栏读它；WebSubmit 没装护栏，用不到。
_ALLOW = threading.local()


@contextlib.contextmanager
def allow_history_writes():
    """当前线程内的历史目录写操作放行（VersionStore 内部维护用）。可重入。"""
    prev = getattr(_ALLOW, "depth", 0)
    _ALLOW.depth = prev + 1
    try:
        yield
    finally:
        _ALLOW.depth = prev


def history_writes_allowed() -> bool:
    return getattr(_ALLOW, "depth", 0) > 0


__all__ = [
    "HISTORY_DIR", "is_history_path", "is_legacy_backup_path",
    "allow_history_writes", "history_writes_allowed",
]
