"""工作目录里「指向同步目录对应位置」的目录链接：唯一放行的一种链接。

目录被挪到同步目录后，工作目录原位置留一个符号链接指向它；两边的相对位置互为镜像。
不在这一种之内的链接（指向别处、二级链接、太深、被 ``reject_name`` 排除的层）一律不算。
"""
import json
import os
from typing import Callable, Optional, Tuple


def read_dir_pair(path: str, work_key: str, sync_key: str) -> Tuple[Optional[str], Optional[str]]:
    """从 JSON 设置文件读 ``(工作目录, 同步目录)``，经 ``expanduser``+``abspath``。

    读不到文件、不是 JSON、缺任一键 → ``(None, None)``，调用方按不放行处理。
    """
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        work = str(d.get(work_key) or "").strip()
        sync = str(d.get(sync_key) or "").strip()
        if not work or not sync:
            return None, None
        return os.path.abspath(os.path.expanduser(work)), os.path.abspath(os.path.expanduser(sync))
    except Exception:                                       # noqa: BLE001  读不到就不放行
        return None, None


def is_mirrored_link(p, work: Optional[str], sync: Optional[str], *, max_depth: int,
                     reject_name: Optional[Callable[[str], bool]] = None) -> bool:
    """``p`` 是不是指向同步目录里对应位置的链接。五条全满足才算：

    ① ``p`` 是链接；② 在工作目录下第 1 到 ``max_depth`` 层，名字没被 ``reject_name`` 排除；
    ③ 链接写的是绝对路径，没有二级链接；④ 与同步目录的相对位置互为镜像；⑤ 目标是实目录。
    """
    if not work or not sync:
        return False
    try:
        p = os.path.abspath(str(p))
        if not os.path.islink(p):                         # ① 得是链接
            return False
        # 比较一律先 realpath 两边（系统级上层链接如 /var→/private/var 不影响判断）；只看 p 自己这一层是不是链接
        real_work, real_sync = os.path.realpath(work), os.path.realpath(sync)
        real_parent = os.path.realpath(os.path.dirname(p))
        rel = os.path.relpath(os.path.join(real_parent, os.path.basename(p)), real_work)
        parts = rel.split(os.sep)                        # ② 层数与名字
        if rel == os.curdir or parts[0] == os.pardir or len(parts) > max_depth:
            return False
        if reject_name is not None and reject_name(parts[-1]):
            return False
        dst = os.readlink(p)                             # ③ 绝对链接、目标不再套链接
        if not os.path.isabs(dst):
            return False
        real_dst = os.path.realpath(dst)
        if os.path.realpath(p) != real_dst:
            return False
        if os.path.relpath(real_dst, real_sync) != rel:  # ④ 与同步目录相对位置互为镜像
            return False
        if os.path.islink(os.path.normpath(dst)) or not os.path.isdir(real_dst):   # ⑤ 目标是实目录
            return False
        return True
    except OSError:
        return False
