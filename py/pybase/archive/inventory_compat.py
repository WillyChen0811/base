"""Inventory collection for the existing WebSubmit reconciliation protocol."""

from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Callable, Dict, Iterable, List, Tuple

from .inventory import _is_junk as is_junk, to_seconds
from .versions import is_document, is_history_path

logger = logging.getLogger(__name__)

def _keep(rel_path: str, include_media: bool) -> bool:
    return include_media or is_document(rel_path)


# ---------------------------------------------------------------- 采集


def walk_local(root: str, include_media: bool = False) -> Tuple[List[Dict], List[str]]:
    """本地：`os.walk` + `stat`，**不读文件内容**。

    垃圾文件与历史版本目录都不进清单——前者服务器上永远不会有（列出来只会报成
    "服务器没有"），后者是档案台账自己的地盘。

    返回 `(entries, failed)`：`failed` 是这一趟**没读到**的目录（相对根的 posix
    路径），交给 `scan` 保护那底下的旧行——一次没权限/没读到不能拿来说"文件没了"。
    """
    out: List[Dict] = []
    failed: List[str] = []
    root = os.path.abspath(root)

    def on_error(exc: OSError) -> None:
        path = getattr(exc, "filename", "") or ""
        failed.append(_rel_dir(root, path))

    for cur, dirs, names in os.walk(root, onerror=on_error):
        dirs[:] = [d for d in dirs
                   if not is_junk(d) and not is_history_path(os.path.join(cur, d))]
        for name in names:
            if is_junk(name):
                continue
            full = os.path.join(cur, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if not _keep(rel, include_media) or is_history_path(full):
                continue
            try:
                st = os.stat(full)
            except OSError:
                # **登记成"这次没读到"，不是"它不在了"**：外接盘没唤醒、文件正
                # 被占着、权限临时变化都会走到这儿，而清单里那条旧记录一旦被当
                # 成 removed 删掉，增量判断就跟着错。与远端整个目录读不动时保护
                # 旧行是同一条
                failed.append(rel)
                continue
            out.append({"rel_path": rel, "size": int(st.st_size),
                        "mtime": to_seconds(st.st_mtime),
                        "is_document": is_document(rel)})
    return out, failed


def _rel_dir(root: str, path: str) -> str:
    """把一个绝对/全路径换算成相对根的 posix 路径；就是根本身给空串。"""
    path = (path or "").replace("\\", "/").strip("/")
    root = (root or "").replace("\\", "/").strip("/")
    if not root or not path.startswith(root):
        return path
    return path[len(root):].strip("/")


def walk_remote(root: str, list_dir: Callable[[str], Iterable[Dict]],
                include_media: bool = False) -> Tuple[List[Dict], List[str]]:
    """远端：递归列目录，**只扫一个项目目录**（几百个文件几秒），不是扫整个根。

    `list_dir(path)` 由调用方注入，条目形状与 `SMBClient.list_dir` 一致
    （name / path / is_dir / size / modified_at）。

    列不动的目录**收集上报**而不是吞掉：原先 `except: continue`，`2-视频` 超时
    一次，扫完凡是"这次没见到"的行就全被判成 removed，个人在办那份因此少认，
    真没并进存档的文件不显示——而用户正是照着这份清单判断"还有什么没上去"。
    """
    out: List[Dict] = []
    failed: List[str] = []
    root = (root or "").replace("\\", "/").strip("/")
    stack = [root]
    while stack:
        cur = stack.pop()
        try:
            entries = list(list_dir(cur))
        except Exception:                                     # noqa: BLE001
            failed.append(_rel_dir(root, cur))
            continue
        for entry in entries:
            name = entry.get("name") or ""
            if not name or is_junk(name):
                continue
            path = (entry.get("path")
                    or (f"{cur}/{name}" if cur else name)).replace("\\", "/").strip("/")
            rel = path[len(root):].lstrip("/") if root and path.startswith(root) else path
            if is_history_path(rel):
                continue
            if entry.get("is_dir"):
                stack.append(path)
                continue
            if not _keep(rel, include_media):
                continue
            out.append({"rel_path": rel, "size": int(entry.get("size") or 0),
                        "mtime": to_seconds(entry.get("modified_at")),
                        "is_document": is_document(rel)})
    return out, failed


def list_local_contents(local_folder: str) -> List[Dict]:
    """列出本地项目文件夹内容

    递归获取文件夹内所有文件和子文件夹信息。

    Args:
        local_folder: 本地文件夹路径

    Returns:
        文件/文件夹列表，每项包含:
        - name: 文件/文件夹名
        - path: 完整路径
        - rel_path: 相对于 local_folder 的路径
        - is_dir: 是否为目录
        - size: 文件大小 (目录为 0)
        - modified: 修改时间 (ISO 格式)
    """
    results = []

    if not os.path.isdir(local_folder):
        logger.error(f"本地文件夹不存在: {local_folder}")
        return results

    for root, dirs, files in os.walk(local_folder):
        # 计算相对路径
        rel_root = os.path.relpath(root, local_folder)
        if rel_root == '.':
            rel_root = ''

        # 添加目录
        for dir_name in dirs:
            dir_path = os.path.join(root, dir_name)
            rel_path = os.path.join(rel_root, dir_name) if rel_root else dir_name
            stat = os.stat(dir_path)
            results.append({
                'name': dir_name,
                'path': dir_path,
                'rel_path': rel_path,
                'is_dir': True,
                'size': 0,
                'modified': datetime.fromtimestamp(stat.st_mtime).isoformat(),
            })

        # 添加文件
        for file_name in files:
            # 跳过隐藏文件和临时文件
            if file_name.startswith('.') or file_name.startswith('~'):
                continue

            file_path = os.path.join(root, file_name)
            rel_path = os.path.join(rel_root, file_name) if rel_root else file_name
            stat = os.stat(file_path)
            results.append({
                'name': file_name,
                'path': file_path,
                'rel_path': rel_path,
                'is_dir': False,
                'size': stat.st_size,
                'modified': datetime.fromtimestamp(stat.st_mtime).isoformat(),
            })

    return results
