"""传档根目录（在办 / 个人在办 / 存档）在项目目录表里的口径。

根目录配置本身在 ``filecore/archive/roots.py``（``load(store)`` 给 ``[{kind, path, depth, personal}]``）；
shared 不碰 store，调用方把 load 出来的清单原样传进来。这里只管三件事：

- 一条根算哪个 ``place``：``vault`` 存档 / ``working_personal`` 个人在办 / ``working`` 在办；
- 一个目录归哪条根：**路径前缀命中最长的那条**（个人分区在公共在办底下，取短的会把它算成公共的，
  同 ``archive/locations._root_of``），再看它在不在那条根的层级以内——超出层级的不归别的根；
- 根目录配置的指纹：配置改了，项目目录表要重新对账。
"""

import hashlib
import json
from typing import Dict, Iterable, List, Optional

WORKING, WORKING_PERSONAL, VAULT = "working", "working_personal", "vault"
PLACE_LABELS = {WORKING: "在办", WORKING_PERSONAL: "个人在办", VAULT: "存档"}
# 根目录的 kind 只有两种（同 archive/roots.LABELS）；个人在办是 working 里标了 personal 的那条
KIND_LABELS = {WORKING: "在办", VAULT: "存档"}


def norm_path(path: Optional[str]) -> str:
    """共享内的相对 posix 路径，无首尾 `/`（同 file_scanner.normalize_smb_path）。"""
    return (path or "").replace("\\", "/").strip("/")


def place_of(root: Dict) -> str:
    if root.get("kind") == VAULT:
        return VAULT
    return WORKING_PERSONAL if root.get("personal") else WORKING


def prepare(roots: Iterable[Dict]) -> List[Dict]:
    """规整根目录清单：路径归一、层级至少 1、去掉空路径；最长（最具体）的排前面。"""
    out = []
    for r in roots or []:
        path = norm_path((r or {}).get("path"))
        if not path:
            continue
        try:
            depth = max(1, int(r.get("depth") or 1))
        except (TypeError, ValueError):
            depth = 1
        kind = VAULT if r.get("kind") == VAULT else WORKING
        out.append({"kind": kind, "path": path, "depth": depth,
                    "personal": bool(r.get("personal")) and kind == WORKING})
    out.sort(key=lambda x: -len(x["path"]))
    return out


def root_of(path: str, roots: Iterable[Dict]) -> Optional[Dict]:
    """目录前缀命中最长的那条根（不看层级）；都不在给 None。roots 要先 :func:`prepare`。"""
    p = norm_path(path)
    for r in roots:
        if p != r["path"] and p.startswith(r["path"] + "/"):
            return r
    return None


def level_under(path: str, root: Dict) -> int:
    """目录在根下第几层（根的直接子目录是 1）。"""
    return norm_path(path)[len(root["path"]) + 1:].count("/") + 1


def belong(path: str, roots: Iterable[Dict]) -> Optional[Dict]:
    """目录归哪条根：前缀最长的那条，且在它的层级以内；否则 None。roots 要先 :func:`prepare`。"""
    r = root_of(path, roots)
    return r if r is not None and level_under(path, r) <= r["depth"] else None


def place_of_location(kind: str, path: str, root_path: str, roots: Iterable[Dict]) -> Optional[str]:
    """``project_locations`` 一行算哪个 place（同 ``locations.stage_kind``）；本地位置给 None。

    优先认存下来的 ``root_path``，没存或配置改过时按路径前缀回找。"""
    if kind == VAULT:
        return VAULT
    if kind != WORKING:
        return None
    rp = norm_path(root_path)
    hit = next((r for r in roots if rp and r["path"] == rp), None) or root_of(path, roots)
    return WORKING_PERSONAL if hit and hit["personal"] else WORKING


def roots_key(roots: Iterable[Dict]) -> str:
    """根目录配置的指纹（顺序无关）：对账时记下，找项目时比一下，配置改过就重新对账。"""
    items = sorted((r["kind"], r["path"], r["depth"], r["personal"]) for r in prepare(roots))
    return hashlib.sha1(json.dumps(items, ensure_ascii=False).encode("utf-8")).hexdigest()
