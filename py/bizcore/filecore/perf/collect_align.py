"""收进项目目录时，归档那份 jmx 的并发数与运行时间对齐这次运行。

为什么要对齐见 `collect_to_project` 的模块说明。这里两件事：只读预检（要不要改、
给界面确认用的 token），与真正改写拷过去的那一份（工作区那份不动）。
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import Dict, List

from .layout import ScriptLayout


def _alignment_plan(workspace, script: str, run_name: str) -> Dict:
    """只读预检：复制后的 JMX 是否需要改写。"""
    from . import parameterize, runmeta
    layout = ScriptLayout(workspace.scripts_dir, script)
    if not os.path.isfile(layout.jmx_path):
        return {"needed": False}
    picked = next((r for r in layout.list_runs() if r["run_name"] == run_name), None)
    if not picked:
        return {"needed": False}
    current = parameterize.read(layout.jmx_path)
    meta = runmeta.read(layout, picked.get("run_name") or "")
    try:
        current_users = int(float(current.get("users") or 0))
        current_duration = int(float(current.get("duration_s") or 0))
    except (TypeError, ValueError):
        current_users, current_duration = 0, 0
    wanted_users = int(meta.get("vu") or 0)
    wanted_duration = int(meta.get("duration_s") or 0)
    wanted_ramp = int(meta.get("ramp") or 1)
    wanted_loops = -1 if wanted_duration else 1
    # **逐组比,不是只比第一组**：`parameterize.apply` 改的是所有主线程组,
    # 只比第一组的话,第一组恰好对得上、第二组不对时这里会判成"不用改",
    # 归档副本里第二组被静默改写,而界面上一个字都没有。
    groups = current.get("groups") or []
    current_groups = []
    for g in groups:
        try:
            g_users = int(float(g.get("users") or 0))
            g_duration = int(float(g.get("duration_s") or 0))
        except (TypeError, ValueError):
            g_users, g_duration = 0, 0
        current_groups.append({
            "name": g.get("name") or "", "users": g_users,
            "ramp": g.get("ramp") or "", "duration_s": g_duration,
            "scheduler": bool(g.get("scheduler")), "loops": g.get("loops") or "",
        })
    matches = bool(current.get("ok")) and bool(current_groups) and all(
        g["users"] == wanted_users and g["duration_s"] == wanted_duration
        and g["scheduler"] == bool(wanted_duration) for g in current_groups)
    token_data = {
        "run_name": picked.get("run_name") or "", "users": wanted_users,
        "ramp": wanted_ramp, "duration": wanted_duration,
        "scheduler": bool(wanted_duration), "loops": wanted_loops,
    }
    with open(layout.jmx_path, "rb") as f:
        token_data["jmx_sha256"] = hashlib.sha256(f.read()).hexdigest()
    return {
        "needed": not matches, "script": script,
        "run_name": picked.get("run_name") or "",
        "current_groups": current_groups,
        "current_users": current_users,
        "current_duration_s": current_duration,
        "wanted_users": wanted_users,
        "current_ramp": current.get("ramp") or "",
        "wanted_ramp": wanted_ramp,
        "wanted_duration_s": wanted_duration,
        "current_scheduler": bool(current.get("scheduler")),
        "wanted_scheduler": bool(wanted_duration),
        "current_loops": current.get("loops") or "",
        "wanted_loops": wanted_loops,
        "token": hashlib.sha256(json.dumps(
            token_data, sort_keys=True).encode("utf-8")).hexdigest(),
        "duration_source": meta.get("duration_source") or
                           ("plan" if not meta.get("estimated") else "estimated"),
        "duration_warning": meta.get("duration_warning") or "",
    }


def _align_jmx(dest_jmx: str, layout: ScriptLayout, picked: Dict,
               notes: List[str]) -> None:
    """把归档那份 jmx 里的并发数与运行时间，改成**这次运行**的那组数。

    工作区那份 jmx 里写的是最后一次点「应用到脚本」的值——中间可能又跑过别的
    并发，也可能在调试页试跑过一遍（那会把它写成 1 线程跑一遍）。原样拷过去，
    档案里就是一份"脚本说 1 个线程、结果却是 300 并发压出来的"，而这两样正是
    翻档案的人要对照着看的。

    **只动拷过去那一份**，工作区里那份一个字节都不碰：它还要接着跑。
    改不成只记一句——脚本与结果都已经收进来了，为对齐两个数字把整件事判成失败
    没道理（与"记录与任务名更新失败只报警告"同一条）。
    """
    if not dest_jmx or not os.path.isfile(dest_jmx):
        return
    from . import runmeta
    meta = runmeta.read(layout, picked.get("run_name") or "")
    from . import parameterize
    current = parameterize.read(dest_jmx)
    # 逐组比，与 `_alignment_plan` 同一条口径：`apply` 改所有主线程组，
    # 只比第一组会把"第二组还没对齐"判成一致，然后原样留着。
    groups = current.get("groups") or []
    try:
        same = bool(groups) and all(
            int(float(g.get("users") or 0)) == int(meta.get("vu") or 0)
            and int(float(g.get("duration_s") or 0)) ==
                int(meta.get("duration_s") or 0)
            and bool(g.get("scheduler")) == bool(meta.get("duration_s"))
            for g in groups)
    except (TypeError, ValueError):
        same = False
    if current.get("ok") and same:
        notes.append("归档 JMX 参数与本次运行一致，保留原文件未改写")
        return
    res = runmeta.apply_to(dest_jmx, meta)
    if not res.get("ok"):
        notes.append(f"归档这份 jmx 里的并发/时间没对上这次运行："
                     f"{res.get('error', '改不了')}")
        return
    how = runmeta.describe(meta)
    notes.append(f"归档这份 jmx 已按这次运行改成：{how}" if how else
                 "归档这份 jmx 已按这次运行对齐并发/时间")
