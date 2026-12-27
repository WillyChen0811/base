"""回收站：删之前先挪进来，不直接抹掉。收两种东西——整个脚本，或某一次运行。

一个脚本目录里躺着的是 jmx、历史副本，以及**每一次压测的 jtl 与 HTML 报告**——
报告是照着 jtl 生成的，jtl 没了就再也补不出来，除非重新压一遍（而被测系统当时
那个状态多半已经不在了）。这类东西的删除不能是一步到位的。

    <性能工作区>/.trash/<脚本名>_<删除时间>/            整个脚本
    <性能工作区>/.trash/<脚本名>_<运行名>_<删除时间>/    一次运行的四件产物

**条目是哪一种，看目录里的 `.trashinfo`**，不按目录名去猜：脚本名与运行名里
什么字符都可能有，靠名字分辨迟早分错一个，而分错的后果是还原到错地方。
存量条目没有这个文件，一律当脚本（那时候只有脚本能进回收站）。

四条：

- **整个脚本目录原样搬进去**，不做筛选。用户删的是"这个脚本连同它跑过的一切"，
  挑挑拣拣地留一部分，还原的时候就凑不回原样了。
- **删除时间进目录名**，同一个脚本删了又建、再删一次不会撞（撞了就是把上一次
  的覆盖掉，而回收站的意义正是"还留着"）。
- **还原时目标已存在就拒绝**，不合并不覆盖：同名脚本谁赢没有正确答案。
- **不自动清空**。回收站自己会一直占地方，但"帮你清掉过期的"是这类功能最容易
  伤到人的地方——用户以为东西还在。要清由他在界面上点。
- **附表还在用的截图不跟着删**。附表记录和报告历史版本里记的是截图的原路径，
  所以彻底删除时把它放回 `scripts/<脚本名>/` 下原来的位置，路径照样指得到。
  哪些要留由调用方查库决定（`pictures` 列出来，`keep` 传回来）。
"""

from __future__ import annotations

import filecmp
import json
import os
import re
import shutil
import time
from typing import Dict, Iterable, List

from .layout import PICTURE_EXTS, SHOT_SUFFIX, only_pictures

TRASH_DIR = ".trash"
# 条目是脚本还是一次运行，记在这个文件里（按目录名去猜迟早猜错一个）
INFO_NAME = ".trashinfo"

# 目录名尾部的 `_260810_124933`（同一秒删两次会再挂个 `-1`）。
# **时间戳里带一个下划线**，所以不能按最后一个下划线切——`老脚本_260810_124933`
# 会被切成 `老脚本_260810`，还原出来就是个名字带日期的怪脚本。
_STAMP_RE = re.compile(r"_\d{6}_\d{6}(?:-\d+)?$")

# 一次运行在 runs/ 里的产物，除了 `<运行名>.jtl/.log/.plan.json` 这类**以点起头**
# 的，还有这两个不带点的：JMeter 的 HTML 报告目录，与照着它命名的自动截图
# （`link.statistics_image_path` = 报告目录 + `_statistics.png`）
_RUN_SUFFIXES = ("_report", SHOT_SUFFIX)


def _script_of(entry: str) -> str:
    return _STAMP_RE.sub("", entry or "") or entry


def trash_root(workspace) -> str:
    return os.path.join(workspace.root, TRASH_DIR)


def move_to_trash(workspace, script_name: str) -> dict:
    """把一个脚本整目录挪进回收站。"""
    from .layout import ScriptLayout
    layout = ScriptLayout(workspace.scripts_dir, script_name)
    if not os.path.isdir(layout.dir):
        return {"ok": False, "error": "这个脚本不在了"}

    root = trash_root(workspace)
    os.makedirs(root, exist_ok=True)
    entry = f"{layout.name}_{time.strftime('%y%m%d_%H%M%S')}"
    dest = os.path.join(root, entry)
    n = 1
    while os.path.exists(dest):
        dest = os.path.join(root, f"{entry}-{n}")
        n += 1

    try:
        shutil.move(layout.dir, dest)
    except (OSError, shutil.Error) as e:
        return {"ok": False, "error": f"挪不动：{e}"}
    return {"ok": True, "entry": os.path.basename(dest), "path": dest}


def move_run_to_trash(workspace, script_name: str, run_name: str) -> dict:
    """把**一次运行**的产物挪进回收站（jtl / log / HTML 报告 / 那次的截图）。

    删一条附表记录时连它那次运行一起删走这里。**不直接抹掉**：jtl 没了报告
    再也补不出来，而删记录往往只是"这一轮不要了"，隔天想起来还得能捞回来。
    """
    from .layout import ScriptLayout
    layout = ScriptLayout(workspace.scripts_dir, script_name)
    # 两种都能删：试跑的产物同样要能收拾（test=None）
    run = next((r for r in layout.list_runs(test=None)
                if r["run_name"] == run_name), None)
    if run is None:
        return {"ok": False, "error": "工作区里没有这次运行"}

    root = trash_root(workspace)
    os.makedirs(root, exist_ok=True)
    entry = f"{layout.name}_{run_name}_{time.strftime('%y%m%d_%H%M%S')}"
    dest = os.path.join(root, entry)
    n = 1
    while os.path.exists(dest):
        dest = os.path.join(root, f"{entry}-{n}")
        n += 1
    os.makedirs(dest)

    moved = []
    # 那次运行在 runs/ 下的一切：四件产物之外，自动截的 statistics.png 也在这儿
    runs_dir = os.path.join(layout.dir, "runs")
    for name in sorted(os.listdir(runs_dir)) if os.path.isdir(runs_dir) else []:
        if not _belongs_to_run(name, run_name):
            continue
        try:
            shutil.move(os.path.join(runs_dir, name), os.path.join(dest, name))
            moved.append(name)
        except (OSError, shutil.Error) as e:
            return {"ok": False, "error": f"挪不动 {name}：{e}"}

    _write_info(dest, {"kind": "run", "script": layout.name, "run_name": run_name})
    return {"ok": True, "entry": os.path.basename(dest), "path": dest, "moved": moved}


def _belongs_to_run(name: str, run_name: str) -> bool:
    """runs/ 里这个文件是不是这次运行的产物。

    **不能用裸 `startswith(run_name)`**：试跑的运行名就是压测运行名后面加一个
    `_试跑`（见 `layout.TEST_SUFFIX`），于是压测运行 `250609_edit_1vu_01` 是试跑
    运行 `250609_edit_1vu_01_试跑` 的前缀——实测删前者会把后者的 jtl、log、
    报告目录、截图一并挪进回收站。试跑固定 1 并发、序号又与压测各数各的，
    "跑一次 1 并发冒烟 + 试跑过一遍"就撞上了。后果有两条，都不响：试跑那次从
    「试跑历史」里**无声消失**；而回收站里那条只标着压测那次的运行名，用户照它
    `purge` 就把试跑**彻底删了**。（还原倒是回得来——`_restore_run` 是整目录放回、
    不按运行名筛——但那时他早已不知道里面还躺着别人。）

    判据因此是"运行名 + 已知后缀"：`.jtl`/`.log`/`.plan.json` 这些**以点起头**的
    一律算（将来多一种产物不用回来改这里），另外只认 `_RUN_SUFFIXES` 那两个。
    """
    if not name.startswith(run_name):
        return False
    rest = name[len(run_name):]
    return rest.startswith(".") or rest in _RUN_SUFFIXES


def _write_info(path: str, info: dict) -> None:
    try:
        with open(os.path.join(path, INFO_NAME), "w", encoding="utf-8") as f:
            json.dump(info, f, ensure_ascii=False)
    except OSError:
        pass        # 写不上就当脚本条目处理，不为一个说明文件让删除失败


def _read_info(path: str) -> dict:
    try:
        with open(os.path.join(path, INFO_NAME), "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except (OSError, ValueError):
        return {}


def list_trash(workspace) -> List[dict]:
    """回收站里有什么，**新删的在前**。以目录为准。"""
    root = trash_root(workspace)
    if not os.path.isdir(root):
        return []
    out = []
    for name in os.listdir(root):
        path = os.path.join(root, name)
        if not os.path.isdir(path):
            continue
        try:
            st = os.stat(path)
        except OSError:
            continue
        info = _read_info(path)
        kind = info.get("kind") or "script"
        out.append({
            "entry": name,
            "kind": kind,
            "script": info.get("script") or _script_of(name),
            "run_name": info.get("run_name") or "",
            "path": path,
            "at": getattr(st, "st_birthtime", st.st_ctime),
            "bytes": _size_of(path),
            "n_runs": 1 if kind == "run" else _count_runs(path),
        })
    out.sort(key=lambda x: x["at"], reverse=True)
    return out


def restore(workspace, entry: str) -> dict:
    """还原。**同名已存在就拒绝**，不合并不覆盖。"""
    src = _resolve(workspace, entry)
    if not src:
        return {"ok": False, "error": "回收站里没有这一条"}
    info = _read_info(src)
    if info.get("kind") == "run":
        return _restore_run(workspace, src, info)
    script = _script_of(entry)
    dest = os.path.join(workspace.scripts_dir, script)
    if only_pictures(dest):
        # 只剩替附表留着的截图，不算同名脚本：并进来一起放回去
        error = _take_back_pictures(dest, src)
        if error:
            return {"ok": False, "error": error}
    if os.path.exists(dest):
        return {"ok": False,
                "error": f"工作区里已经有一个叫「{script}」的脚本了，"
                         "先给它改个名或删掉，再还原这一条"}
    os.makedirs(workspace.scripts_dir, exist_ok=True)
    try:
        shutil.move(src, dest)
    except (OSError, shutil.Error) as e:
        return {"ok": False, "error": f"还原失败：{e}"}
    return {"ok": True, "script": script, "dir": dest}


def _restore_run(workspace, src: str, info: dict) -> dict:
    """把一次运行放回 `scripts/<脚本>/runs/`。

    **脚本目录不在了就拒绝**，不替用户凭空建一个：那个脚本连 jmx 都没有，
    还原出来是一堆孤零零的结果文件，运行页上看着像"脚本还在"，点开却跑不了。
    """
    from .layout import ScriptLayout
    script = info.get("script") or ""
    layout = ScriptLayout(workspace.scripts_dir, script)
    if not os.path.isdir(layout.dir) or only_pictures(layout.dir):
        return {"ok": False,
                "error": f"脚本「{script}」已经不在工作区里了，先把它还原回来"}
    runs_dir = os.path.join(layout.dir, "runs")
    os.makedirs(runs_dir, exist_ok=True)

    names = [n for n in sorted(os.listdir(src)) if n != INFO_NAME]
    clash = [n for n in names if os.path.exists(os.path.join(runs_dir, n))]
    if clash:
        return {"ok": False,
                "error": f"这次运行的结果已经在工作区里了（{clash[0]} 等 "
                         f"{len(clash)} 个），不覆盖"}
    for n in names:
        try:
            shutil.move(os.path.join(src, n), os.path.join(runs_dir, n))
        except (OSError, shutil.Error) as e:
            return {"ok": False, "error": f"还原失败：{e}"}
    shutil.rmtree(src, ignore_errors=True)
    return {"ok": True, "script": script, "run_name": info.get("run_name") or "",
            "dir": runs_dir}


def _take_back_pictures(kept_dir: str, src: str) -> str:
    """把留在工作区的截图并进要还原的脚本目录，返回出错原因（没错为空串）。"""
    files = [os.path.relpath(os.path.join(d, n), kept_dir)
             for d, _dirs, names in os.walk(kept_dir) for n in names if n != ".DS_Store"]
    clash = [rel for rel in files if os.path.exists(os.path.join(src, rel))]
    if clash:
        return f"附表在用的截图与要还原的重名了（{clash[0]} 等 {len(clash)} 个），不覆盖"
    try:
        for rel in files:
            dest = os.path.join(src, rel)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.copy2(os.path.join(kept_dir, rel), dest)
        shutil.rmtree(kept_dir)
    except OSError as e:
        return f"还原失败：{e}"
    return ""


def pictures(workspace, entry: str = "") -> List[Dict[str, str]]:
    """回收站里的图片：现在在哪（``file``），删之前在哪（``home``）。``entry`` 留空 = 全部。"""
    out = []
    for item in list_trash(workspace):
        if entry and item["entry"] != entry:
            continue
        base = os.path.join(workspace.scripts_dir, item["script"])
        if item["kind"] == "run":
            base = os.path.join(base, "runs")
        for folder, _dirs, names in os.walk(item["path"]):
            for name in sorted(names):
                if name.lower().endswith(PICTURE_EXTS):
                    path = os.path.join(folder, name)
                    out.append({"entry": item["entry"], "file": path,
                                "home": os.path.join(base, os.path.relpath(path, item["path"]))})
    return out


def gone_runs(workspace, entry: str = "") -> Dict[str, set]:
    """回收站里有、工作区里已经没有的运行：``{脚本: {运行名}}``。``entry`` 留空 = 全部。"""
    from .layout import ScriptLayout

    out: Dict[str, set] = {}
    for item in list_trash(workspace):
        if entry and item["entry"] != entry:
            continue
        runs = os.path.join(item["path"], "runs")
        names = [item["run_name"]] if item["kind"] == "run" else [
            name[:-4] for name in (os.listdir(runs) if os.path.isdir(runs) else []) if name.endswith(".jtl")]
        here = {r["run_name"] for r in ScriptLayout(workspace.scripts_dir, item["script"]).list_runs(test=None)}
        if set(names) - here:
            out.setdefault(item["script"], set()).update(set(names) - here)
    return out


def run_names(workspace, script: str) -> set:
    """回收站里这个脚本的运行名（整个脚本删掉的给产物文件名）：还能还原，新的运行不能占用。"""
    from .layout import safe_name

    out = set()
    for item in list_trash(workspace):
        if safe_name(item["script"]) == safe_name(script):
            runs = os.path.join(item["path"], "runs")
            out |= {item["run_name"]} if item["kind"] == "run" else set(os.listdir(runs) if os.path.isdir(runs) else [])
    return out


def _occupied(file: str, home: str) -> bool:
    """原位置是不是已经被别的文件占着（内容相同的图不算被占）。"""
    if not os.path.lexists(home):
        return False
    return not (os.path.isfile(home) and filecmp.cmp(file, home, shallow=False))


def _put_back(file: str, home: str) -> str:
    """把截图放回原来的位置。内容相同的图已经在原处就算放好了；被别的文件占着就拒绝，不另起名字。"""
    if os.path.lexists(home):
        if os.path.isfile(home) and filecmp.cmp(file, home, shallow=False):
            return home
        raise FileExistsError(f"附表在用的截图原位置已被别的文件占用：{home}")
    os.makedirs(os.path.dirname(home), exist_ok=True)
    shutil.copy2(file, home)
    return home


def purge(workspace, entry: str, keep: Iterable[str] = ()) -> dict:
    """彻底删掉回收站里的一条。**这一步之后就真没了。**

    ``keep`` 是要留下的截图（`pictures` 给的 ``file``）：先查完原位置有没有被别的文件占着，
    都没占再一起放回原处；有一张放不回去就整条不删。
    """
    src = _resolve(workspace, entry)
    if not src:
        return {"ok": False, "error": "回收站里没有这一条"}
    keep, kept = set(keep), []
    to_keep = [item for item in pictures(workspace, os.path.basename(src))
               if item["file"] in keep] if keep else []
    try:
        occupied = [item["home"] for item in to_keep if _occupied(item["file"], item["home"])]
        if occupied:
            return {
                "ok": False,
                "error": f"附表在用的截图原位置已被别的文件占用，没有删除：{'、'.join(occupied)}",
                "kept": [],
            }
        for item in to_keep:
            kept.append(_put_back(item["file"], item["home"]))
        shutil.rmtree(src)
    except OSError as e:
        return {"ok": False, "error": f"删不掉：{e}", "kept": kept}
    return {"ok": True, "kept": kept}


def empty(workspace, keep: Iterable[str] = ()) -> dict:
    """清空回收站。``keep`` 同 `purge`。"""
    keep, items = set(keep), list_trash(workspace)
    failed, errors, kept = [], [], []
    for it in items:
        res = purge(workspace, it["entry"], keep)
        kept += res.get("kept") or []
        if not res["ok"]:
            failed.append(it["entry"])
            if res.get("error"):
                errors.append(res["error"])
    out = {"ok": not failed, "purged": len(items) - len(failed), "failed": failed, "kept": kept}
    if errors:
        out["error"] = "；".join(dict.fromkeys(errors))
    return out


def _resolve(workspace, entry: str) -> str:
    """条目名 → 目录。**名字来自界面，要挡住 `../`**：这一步之后是移动与删除。"""
    name = os.path.basename(str(entry or "")).strip()
    if not name or name.startswith("."):
        return ""
    root = trash_root(workspace)
    path = os.path.join(root, name)
    if os.path.abspath(os.path.dirname(path)) != os.path.abspath(root):
        return ""
    return path if os.path.isdir(path) else ""


def _count_runs(path: str) -> int:
    runs = os.path.join(path, "runs")
    if not os.path.isdir(runs):
        return 0
    return len([n for n in os.listdir(runs) if n.endswith(".jtl")])


def _size_of(path: str) -> int:
    total = 0
    for dirpath, _dirs, names in os.walk(path):
        for n in names:
            try:
                total += os.path.getsize(os.path.join(dirpath, n))
            except OSError:
                pass
    return total
