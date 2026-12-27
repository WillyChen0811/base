"""换性能工作区：**把已经有的东西带过去**，不是换个空目录从头再来。

工作区里攒的是干过的活——部署好的 JMeter、脚本、每一次压测的 jtl 与 HTML 报告、
附表截图。换目录（换到大盘上、挪到外置硬盘、公司换了共享盘）时如果只是把配置里的
路径一改，用户看到的就是"我的脚本和压测记录全没了"，而东西其实还在旧目录里躺着，
只是没人告诉他。所以换目录这件事，默认动作是**搬过去**。

三档，由用户选，不替他定：

    move  搬过去（默认）。JMeter 目录几百 MB，拷一份纯属浪费；旧目录腾空
    copy  复制一份。旧目录还要留着给别人用 / 不确定新盘靠不靠谱时用
    none  只改路径，什么都不带。新目录里本来就有一套时用

**目标已有同名条目一律不覆盖**，整件事停下来报给用户看。合并两个工作区涉及
"同名脚本谁赢"这种没有正确答案的问题，机器猜错一次就是把人家的脚本盖了。

**库里存的截图绝对路径要跟着改**（`shared.db.perf_appendix.repoint_workspace`）——
文件跟着搬走了，库里那串还指着旧位置，导出的报告里就是少了图，而附表界面上
一切正常，最难发现的那一类。
"""

from __future__ import annotations

import os
import shutil
from typing import Dict, List

from .layout import list_scripts
from .workspace import temp_dir_reason

# 工作区里属于我们的东西。**逐个列出来而不是整个目录搬**：用户可能把工作区
# 选在了一个本来就有别的东西的目录里（下载目录、共享盘根目录），把人家的文件
# 一起搬走是灾难性的。
# `.trash` 也带走：回收站里是用户**还没确认删掉**的东西，换个目录就把它悄悄
# 留在旧工作区，等于替他做了删除的决定
CONTENTS = ("jmeter", "scripts", "appendix", ".trash", ".baseline.json")

MOVE, COPY, NONE = "move", "copy", "none"


def survey(root: str) -> dict:
    """旧工作区里现在有什么，说给用户听——他要据此决定搬还是不搬。"""
    out = {"root": root, "exists": bool(root) and os.path.isdir(root),
           "items": [], "n_scripts": 0, "n_runs": 0, "n_images": 0,
           "bytes": 0, "deployed": False}
    if not out["exists"]:
        return out

    for name in CONTENTS:
        path = os.path.join(root, name)
        if not os.path.exists(path):
            continue
        out["items"].append(name)
        out["bytes"] += _size_of(path)

    out["deployed"] = os.path.isdir(os.path.join(root, "jmeter"))
    scripts = list_scripts(os.path.join(root, "scripts"))
    out["n_scripts"] = len(scripts)
    out["n_runs"] = sum(s.get("n_runs", 0) for s in scripts)
    out["n_images"] = _count_files(os.path.join(root, "appendix"))
    return out


def conflicts(old_root: str, new_root: str) -> List[str]:
    """新目录里已经有的同名条目。有一个就不能搬——不覆盖、不合并。"""
    if not old_root or not new_root or not os.path.isdir(old_root):
        return []
    out = []
    for name in CONTENTS:
        if os.path.exists(os.path.join(old_root, name)) \
                and os.path.exists(os.path.join(new_root, name)):
            out.append(name)
    return out


def check(old_root: str, new_root: str) -> str:
    """能不能搬。返回空串 = 可以，否则是拦下来的理由。"""
    if not new_root:
        return "没有选新目录"
    # 目标不能是临时目录；**源是临时目录不拦**——把东西从那儿救出来正是要做的事
    reason = temp_dir_reason(new_root)
    if reason:
        return reason
    new = os.path.abspath(new_root)
    if not os.path.isdir(new):
        return f"新目录不存在：{new_root}"
    if not old_root or not os.path.isdir(old_root):
        return ""
    old = os.path.abspath(old_root)
    if old == new:
        return "新旧是同一个目录"
    # 搬进自己的子目录会边搬边把源目录改没，整棵树都会乱
    if new.startswith(old + os.sep):
        return "新目录在旧工作区里面，这样搬会把自己搬没"
    if old.startswith(new + os.sep):
        return "旧工作区在新目录里面，不用搬——直接把新目录设成工作区即可"
    return ""


def migrate(old_root: str, new_root: str, mode: str = MOVE) -> dict:
    """把工作区的内容搬/拷到新目录。**只动 CONTENTS 里列的那几样。**"""
    problem = check(old_root, new_root)
    if problem:
        return {"ok": False, "error": problem}
    if mode == NONE or not old_root or not os.path.isdir(old_root):
        return {"ok": True, "moved": [], "mode": NONE}

    dup = conflicts(old_root, new_root)
    if dup:
        return {"ok": False,
                "error": f"新目录里已经有 {'、'.join(dup)}，没有动任何东西。"
                         "请选一个空目录，或者选「只改路径」。"}

    moved: List[str] = []
    for name in CONTENTS:
        src = os.path.join(old_root, name)
        if not os.path.exists(src):
            continue
        dst = os.path.join(new_root, name)
        try:
            if mode == COPY:
                if os.path.isdir(src):
                    shutil.copytree(src, dst)
                else:
                    shutil.copy2(src, dst)
            else:
                shutil.move(src, dst)
        except (OSError, shutil.Error) as e:
            # 半路失败：已经搬过去的那些留在新目录，**如实说出搬到哪一步**。
            # 悄悄回滚更危险——回滚本身也可能失败，那时两边各有一半而用户
            # 以为什么都没发生
            return {"ok": False, "moved": moved, "mode": mode,
                    "error": f"搬到「{name}」时失败：{e}。"
                             f"已经过去的：{'、'.join(moved) or '无'}"}
        moved.append(name)

    return {"ok": True, "moved": moved, "mode": mode}


def _size_of(path: str) -> int:
    if os.path.isfile(path):
        try:
            return os.path.getsize(path)
        except OSError:
            return 0
    total = 0
    for dirpath, _dirs, names in os.walk(path):
        for n in names:
            try:
                total += os.path.getsize(os.path.join(dirpath, n))
            except OSError:
                pass
    return total


def _count_files(path: str) -> int:
    if not os.path.isdir(path):
        return 0
    return sum(len(names) for _d, _dirs, names in os.walk(path))
