"""项目材料历史版本的路径保护规则。

同时检查调用方传入的字面形式和 ``realpath``，避免符号链接绕过历史保护。
"""

from __future__ import annotations

import os
import re


HISTORY_DIR = "历史版本"

# 历史上 `supersede.keep_old` 生成的旧件格式：<原文件名>_YYYYMMDD-HHMMSS[-序号].<扩展名>
# **那套机制已退场**（覆盖不再挪文件，所有版本都在版本库里），但**识别逻辑要留着**：
# 它生成的文件还躺在用户磁盘上，格式体检要能把它们排除出统计。看着"没人再生成它了"
# 就把识别也删掉的话，那些存量文件会被当成正式报告数进去。
_LEGACY_BACKUP = re.compile(
    r"^.+_\d{8}-\d{6}(?:-\d+)?\.[^./\\]+$"
)


def _is_legacy_name(parent: str, name: str) -> bool:
    return "其他" in parent and _LEGACY_BACKUP.fullmatch(name) is not None


def is_history_relpath(path: str) -> bool:
    """Check a share-relative path without inspecting the local filesystem."""
    parts = [part for part in path.replace("\\", "/").split("/") if part and part != "."]
    return HISTORY_DIR in parts or (len(parts) > 1 and _is_legacy_name(parts[-2], parts[-1]))


def _forms(path: str):
    raw = os.path.abspath(os.fspath(path))
    yield raw
    real = os.path.realpath(raw)
    if real != raw:
        yield real


def is_legacy_backup_path(path: str) -> bool:
    """是否为“其他”目录中旧机制留下的平铺时间戳备份。"""
    if not path:
        return False
    for value in _forms(path):
        parent = os.path.basename(os.path.dirname(value))
        if _is_legacy_name(parent, os.path.basename(value)):
            return True
    return False


def is_history_path(path: str) -> bool:
    """是否位于历史版本目录，或是旧机制的严格时间戳备份。"""
    if not path:
        return False
    for value in _forms(path):
        if HISTORY_DIR in os.path.normpath(value).split(os.sep):
            return True
    return is_legacy_backup_path(path)
