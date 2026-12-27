"""脚本历史副本：每次要动 jmx 之前，先留一份。

复杂的编辑在 JMeter GUI 里做，我们这边只是"打开"和"改完回来重新加载"。中间那一段
完全在 JMeter 手里——它一次保存就把整份 jmx 覆盖了，删错一个控制器、把线程组参数
调乱、或者干脆存成了另一个脚本的内容，回来才发现，而**录制出来的那份原稿已经没了**，
只能重录一次。所以副本不是锦上添花，是这条链路必须有的地板。

五条约定：

- **在动手之前存，不在动手之后存**。挂钩点是「用 JMeter 打开」与「重新加载」这两个
  动作：前者存的是"进 JMeter 之前长什么样"，后者存的是"这次改完是什么样"。事后补存
  救不了已经被覆盖掉的那一份。
- **内容没变就不存**（按 sha256 比最新一份）。打开、看一眼、没改就关掉是最常见的
  操作，一路存下去历史里全是一模一样的文件，真正那次改动反而淹在里面。
- **回来时再验一次，没改就把刚才那份收回**（`drop_if_unchanged`）。上一条挡不住
  这种：进 JMeter 之前必须抢先存（它一存盘就把整份 jmx 覆盖了，事后补存救不了），
  可"这趟到底改没改"当时不知道，于是"点开看一眼就关掉"照样留下一份。所以在
  重新加载 / 刷新那一刻拿当前 jmx 与它全文比一次——一样就说明白跑一趟，那份副本
  没多记住任何东西（当前的脚本文件原样在原地）。导出覆盖同理。
  **只验内容**：JMeter 存一次盘会把 XML 整个重排，时间戳、大小都不足为凭。
- **恢复之前也存一份**。恢复本身就是一次覆盖，用户点错了要能再退回来——"回滚把我
  刚改的那版冲了"是比第一次改坏更难受的事。
- **只留最近 KEEP 份**。jmx 通常几十 KB，留 30 份也就一两 MB，但不设上限的话跑上
  一年就是个没人敢看的目录。删的是最旧的，按文件名（时间戳）排。

副本就是一个个 .jmx 文件，没有索引、没有库：目录才是事实。用户自己往
`versions/` 里拷一份进去，界面上照样看得见、照样能恢复。
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import time
from typing import List, Optional

from .layout import ScriptLayout, safe_name

# 留几份。改脚本是低频动作，30 份足够回溯到"上周那版"
KEEP = 30

# 250609_143012_打开编辑
_VER_RE = re.compile(r"^(\d{6}_\d{6})(?:_(.*))?$")


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot(layout: ScriptLayout, note: str = "") -> dict:
    """把当前 jmx 存一份副本。

    **内容与最新一份相同就不存**，返回 `saved=False`——不是失败，是没必要。
    调用方（打开编辑 / 重新加载）不该为此报错，它们的正事是打开和加载。
    """
    jmx = layout.jmx_path
    if not os.path.isfile(jmx):
        return {"saved": False, "reason": "脚本文件不存在"}

    versions = list_versions(layout)
    if versions:
        try:
            if _sha256(jmx) == _sha256(versions[0]["path"]):
                return {"saved": False, "reason": "跟上一份一样，没有变化",
                        "version": versions[0]["version"]}
        except OSError:
            pass  # 读不出来就当变了，多存一份不亏

    os.makedirs(layout.versions_dir, exist_ok=True)
    stamp = time.strftime("%y%m%d_%H%M%S")
    tag = safe_name(note) if note else ""
    version = f"{stamp}_{tag}" if tag else stamp
    dest = os.path.join(layout.versions_dir, f"{version}.jmx")
    # 同一秒内连点两次：后一次不覆盖前一次，补个后缀
    n = 1
    while os.path.exists(dest):
        dest = os.path.join(layout.versions_dir, f"{version}-{n}.jmx")
        n += 1

    try:
        shutil.copy2(jmx, dest)
    except OSError as e:
        return {"saved": False, "reason": f"存副本失败：{e}"}

    _prune(layout)
    return {"saved": True, "version": os.path.splitext(os.path.basename(dest))[0],
            "path": dest}


def drop_if_unchanged(layout: ScriptLayout, version: str) -> dict:
    """刚存的那份副本，事后发现**内容跟当前 jmx 一样** → 收回它。

    副本必须在动手**之前**存（JMeter 一次保存就把整份 jmx 覆盖掉，事后补存救不了
    已经没了的那一份），代价是"这次到底改没改"当时还不知道。于是最常见的一次操作
    ——点开 JMeter 看一眼、什么都没动就关掉——照样留下一份副本。清单里因此攒着
    一堆"打开编辑"，翻的时候分不出哪份是真改过的。

    所以在**回来那一刻**补验一次：当前这份与它一字不差,就说明这一趟没改动,
    那份副本是多余的——当前的脚本文件就在原地,副本没有多记住任何东西。

    **只验内容,不看时间不看谁存的**(sha256 全文比)：JMeter 存一次盘会把 XML
    整个重排,时间戳、大小都不足为凭。

    **只收回点名的那一份**,不在这儿顺手清别的:那些是别的动作留下的,各有各的
    上下文,一起清掉就成了"我上周那版怎么没了"。
    """
    src = _resolve(layout, version)
    if not src or not os.path.isfile(layout.jmx_path):
        return {"dropped": False}
    try:
        if _sha256(src) != _sha256(layout.jmx_path):
            return {"dropped": False, "changed": True}
        os.remove(src)
    except OSError:
        return {"dropped": False}
    return {"dropped": True, "version": version}


def list_versions(layout: ScriptLayout) -> List[dict]:
    """历史副本，**新的在前**。以目录为准，用户手工删掉的就该跟着不见。"""
    if not os.path.isdir(layout.versions_dir):
        return []
    out: List[dict] = []
    for name in os.listdir(layout.versions_dir):
        if not name.lower().endswith(".jmx"):
            continue
        full = os.path.join(layout.versions_dir, name)
        stem = os.path.splitext(name)[0]
        m = _VER_RE.match(stem)
        try:
            st = os.stat(full)
        except OSError:
            continue
        out.append({
            "version": stem,
            "path": full,
            "note": (m.group(2) or "") if m else "",
            # **不能用 mtime**：copy2 把原文件的修改时间一起带过来了，显示出来是
            # "这个脚本上次改于何时"，不是"这份副本什么时候存的"——而列表问的是后者
            "at": getattr(st, "st_birthtime", st.st_ctime),
            "size": st.st_size,
        })
    # 文件名的时间戳排在前，同一秒内的按落盘先后
    out.sort(key=lambda x: (x["version"][:13], x["at"]), reverse=True)
    return out


def restore(layout: ScriptLayout, version: str) -> dict:
    """把某一份副本恢复成当前脚本。**先把现在这份也存一份**再覆盖。"""
    src = _resolve(layout, version)
    if not src:
        return {"ok": False, "error": "这份副本不在了"}

    before = snapshot(layout, "恢复前")
    try:
        shutil.copy2(src, layout.jmx_path)
    except OSError as e:
        return {"ok": False, "error": f"恢复失败：{e}"}
    return {"ok": True, "restored": version,
            "backup": before.get("version", "")}


def delete(layout: ScriptLayout, version: str) -> dict:
    src = _resolve(layout, version)
    if not src:
        return {"ok": False, "error": "这份副本不在了"}
    try:
        os.remove(src)
    except OSError as e:
        return {"ok": False, "error": f"删不掉：{e}"}
    return {"ok": True}


def _resolve(layout: ScriptLayout, version: str) -> Optional[str]:
    """版本名 → 文件路径。**名字来自界面，要挡住 `../`**：这一步之后是覆盖与删除。"""
    stem = os.path.basename(str(version or "")).strip()
    if not stem or stem.startswith("."):
        return None
    if stem.lower().endswith(".jmx"):
        stem = stem[:-4]
    path = os.path.join(layout.versions_dir, f"{stem}.jmx")
    if os.path.abspath(os.path.dirname(path)) != os.path.abspath(layout.versions_dir):
        return None
    return path if os.path.isfile(path) else None


def _prune(layout: ScriptLayout) -> None:
    for item in list_versions(layout)[KEEP:]:
        try:
            os.remove(item["path"])
        except OSError:
            pass
