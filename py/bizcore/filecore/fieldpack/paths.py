"""导入的两条路（现场包与裸产物包）共用的几件小事。"""

from __future__ import annotations

import os
import stat as _stat
from typing import Optional


def safe_rel(rel: str) -> Optional[str]:
    """把包里的路径收拾成一个安全的相对路径，拿不准就返回 None 丢掉这一条。

    zip 里的路径是**别的机器写进去的**，可以是 `../../…` 或绝对路径；照着解压
    就是往用户机器上任意位置写文件。
    """
    rel = rel.replace("\\", "/")
    if not rel or rel.endswith("/"):
        return None
    if rel.startswith("/") or ":" in rel.split("/")[0]:
        return None
    parts = []
    for part in rel.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return None
        parts.append(part)
    return "/".join(parts) if parts else None


def human_bytes(n: int) -> str:
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.1f} GB"
    return f"{n / 1024 ** 2:.0f} MB"


def fix_permissions(script_dir: str) -> None:
    """从 Windows 打的包解到 Mac 上，文件不带 Unix 权限位。

    脚本目录里没有要执行的东西（jmx、csv、jtl 都是数据），所以这里只保证**可读
    可写**——少了写权限的话，回到 Mac 上想改这个脚本会莫名其妙地失败。
    """
    if not os.path.isdir(script_dir):
        return
    for dirpath, dirs, names in os.walk(script_dir):
        for n in list(dirs) + names:
            p = os.path.join(dirpath, n)
            try:
                os.chmod(p, os.stat(p).st_mode | _stat.S_IRUSR | _stat.S_IWUSR)
            except OSError:
                pass
