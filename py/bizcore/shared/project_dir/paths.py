"""项目目录登记用到的几样纯函数：路径字面比较、给界面看的路径、流水号排序、编号别名。

不碰库、不碰盘，迁移 0043 的回填与运行时的登记/对账共用这一份口径——两边各写
一遍的话，"谁是主目录""在不在主目录里面"迟早判得不一样。

流水号排序与路径比较的规则取自 XXYI 的 ``xxyi_work/projpaths.py``（同步单元就是
按它切的），这里照抄，不另立规矩。
"""

from __future__ import annotations

import os
from typing import Iterable, List, Mapping, Optional, Sequence, Tuple

# 编号别名：{编号: [认它时还应一起认的编号…]}。旧→新编号的规则用户还没给，
# 所有按编号匹配的地方先留这个参数，缺省只认自己。
Aliases = Optional[Mapping[str, Sequence[str]]]


def norm_path(path) -> str:
    """路径字面规范化：strip + normpath。**不 realpath、不跟链接**，也不改大小写。"""
    text = str(path or "").strip()
    return os.path.normpath(text) if text else ""


def is_inside(child: str, parent: str) -> bool:
    """`child` 就是 `parent` 或在它里面（两边都先 `norm_path`，字面比较）。"""
    child, parent = norm_path(child), norm_path(parent)
    if not child or not parent:
        return False
    return child == parent or child.startswith(parent.rstrip(os.sep) + os.sep)


def display_path(path: str, work_dir: str) -> str:
    """给界面看的路径：在工作目录底下报相对的，在外面报全路径。

    **项目目录不强制待在工作目录里**（「重新指定目录」能指到任意目录），在外面时
    `os.path.relpath` 会算出 `../../某处`，既不好看也没法双击。
    """
    if not path or not work_dir:
        return path
    a, b = os.path.abspath(path), os.path.abspath(work_dir)
    if a == b or a.startswith(b + os.sep):
        return os.path.relpath(a, b)
    return path


def serial_num(serial) -> Optional[int]:
    """流水号的数字值（"01"→1、"2"→2）；认不出给 None。"""
    try:
        return int(str(serial).strip())
    except (TypeError, ValueError):
        return None


def serial_sort_key(serial) -> Tuple:
    """流水号按**数字**排序；认不出数字的排最后（同数字按原串）。"""
    n = serial_num(serial)
    return (n is None, n if n is not None else 0, str(serial or ""))


def alias_codes(code: str, aliases: Aliases = None) -> List[str]:
    """认 `code` 时要一起认的编号：自己在前，然后 `aliases[code]`，再然后是把
    `code` 列为别名的那些键（别名是双向的"同一个项目"），去重保序。"""
    code = (code or "").strip()
    out: List[str] = [code] if code else []
    if not aliases or not code:
        return out
    extra: List[str] = list(aliases.get(code) or [])
    extra += [k for k, names in aliases.items() if code in (names or ())]
    for c in extra:
        c = (c or "").strip()
        if c and c not in out:
            out.append(c)
    return out


def dedup_paths(paths: Iterable[str]) -> List[str]:
    """规范化后去重，保序；空串丢掉。"""
    out: List[str] = []
    for p in paths:
        n = norm_path(p)
        if n and n not in out:
            out.append(n)
    return out
