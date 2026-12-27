"""把现场包导进来。

**先查后导，查不过就不导**（用户定的口径）：本机已经有同名脚本或同名录制任务时
一律拦下，把要清理的东西一条条列出来，用户点了"删掉它们再导入"才继续。

自动改名那条路没走：现场包里的脚本名与录制任务名，正是用户在现场给它起的名字，
悄悄改成 `xxx_2` 之后，他回来找的是原来那个名字，而两份长得一模一样的东西摆在
列表里，哪份是新导的分不出来。

**冲突是逐条的**：一个包里五个脚本，只有一个撞名时，清理清单里就只有那一个——
用不着为它把另外四个也删一遍。
"""

from __future__ import annotations

import json
import os
import shutil
import zipfile
from typing import Callable, Dict, List, Optional

from . import loose
from .pack import (BODIES_PREFIX, FORMAT_ID, FORMAT_VERSION, MANIFEST_NAME,
                   SCRIPTS_PREFIX, SESSIONS_PREFIX)
from .paths import fix_permissions, human_bytes, safe_rel


class PackError(ValueError):
    """包本身不对（不是现场包、坏了、版本太新）。"""


def _read_manifest(zf: zipfile.ZipFile) -> dict:
    try:
        raw = zf.read(MANIFEST_NAME)
    except KeyError:
        raise PackError("这不是现场包（里面没有 manifest.json）")
    try:
        man = json.loads(raw.decode("utf-8"))
    except ValueError as e:
        raise PackError(f"包里的 manifest.json 读不了：{e}")
    if man.get("format") != FORMAT_ID:
        raise PackError("这不是现场包")
    if int(man.get("version") or 0) > FORMAT_VERSION:
        raise PackError("这个包是更新版本的程序导出的，请先升级本机程序")
    return man


def _is_fieldpack(zip_path: str) -> bool:
    """这是我们自己导出的现场包吗？看有没有 manifest.json 就够了。

    **没有的不当坏包退回去**：现场那台机器上的人直接把 JMeter 产物拷出来打个 zip
    发回来是常事，那种照收（见 `loose.py`）。读不出目录表的（文件坏了、根本不是
    zip）当现场包处理，好让下面那段报出它到底怎么坏的。单个 jmx 文件不是 zip，
    但它是 `loose` 认的那一种。
    """
    if loose.is_bare_jmx(zip_path):
        return False
    try:
        with zipfile.ZipFile(zip_path) as zf:
            return MANIFEST_NAME in zf.namelist()
    except (OSError, zipfile.BadZipFile):
        return True


def _script_detail(script_dir: str) -> str:
    runs_dir = os.path.join(script_dir, "runs")
    n_runs = 0
    if os.path.isdir(runs_dir):
        n_runs = len([n for n in os.listdir(runs_dir) if n.endswith(".jtl")])
    total = 0
    for dirpath, _dirs, names in os.walk(script_dir):
        for n in names:
            try:
                total += os.path.getsize(os.path.join(dirpath, n))
            except OSError:
                pass
    return f"本机已有同名脚本，跑过 {n_runs} 次，占 {human_bytes(total)}"


def inspect(zip_path: str, workspace, store,
            appendix_scripts: Optional[List[dict]] = None) -> dict:
    """看看这个包里有什么、跟本机有没有撞上。**只读，什么都不改。**

    `appendix_scripts` 是本机附表记录里挂着的脚本（`[{script_task, run_name,
    project_code, report_serial}]`），由调用方从主库取——这一层不认识报告库。
    """
    if not os.path.isfile(zip_path):
        return {"ok": False, "error": f"文件不存在：{zip_path}"}

    if not _is_fieldpack(zip_path):
        return loose.inspect(zip_path, workspace)

    try:
        with zipfile.ZipFile(zip_path) as zf:
            man = _read_manifest(zf)
            entries = zf.infolist()
    except PackError as e:
        return {"ok": False, "error": str(e)}
    except (OSError, zipfile.BadZipFile) as e:
        return {"ok": False, "error": f"包打不开，可能没传完整：{e}"}

    scripts = [s for s in (man.get("scripts") or []) if s.get("name")]
    sessions = man.get("sessions") or []
    need_bytes = sum(e.file_size for e in entries)

    conflicts: List[dict] = []

    for s in scripts:
        script_dir = os.path.join(workspace.scripts_dir, s["name"])
        if os.path.isdir(script_dir):
            conflicts.append({
                "kind": "script",
                "name": s["name"],
                "detail": _script_detail(script_dir),
                "action": "删除（进回收站，可还原）",
            })

    # 录制任务按名字认重：库里的主键是自增 id，两台机器各数各的，撞不撞看的是
    # 用户给它起的那个名字——列表里也是按名字找的
    have = {}
    for row in store.list_sessions(saved_only=True):
        have.setdefault((row.get("name") or "").strip(), []).append(row)
    for s in sessions:
        want = (s.get("name") or "").strip()
        if not want:
            continue
        for row in have.get(want, []):
            conflicts.append({
                "kind": "session",
                "name": want,
                "session_id": row.get("id"),
                "detail": f"本机已有同名录制任务（{row.get('n_requests', '?')} 条请求）",
                "action": "删除（连同它录到的请求，删了回不来）",
            })

    # 附表记录挂着同名脚本：**不拦，但一定要说**。删脚本不会动附表记录，
    # 而记录里存的是脚本名与运行名，新导进来的那次运行多半不叫同一个名字，
    # 于是那条附表就指了个空——界面上一切正常，只有导报告时才发现表是空的
    names = {s["name"] for s in scripts}
    warnings: List[dict] = []
    for row in appendix_scripts or []:
        if (row.get("script_task") or "") in names:
            warnings.append({
                "kind": "appendix",
                "detail": f"报告 {row.get('project_code', '')}-{row.get('report_serial', '')} "
                          f"有一条附表记录挂着脚本「{row.get('script_task')}」的运行"
                          f"「{row.get('run_name') or '未指定'}」，"
                          f"换成新导入的脚本后可能要重新选一次运行",
            })

    free = 0
    try:
        free = shutil.disk_usage(workspace.root).free
    except OSError:
        pass
    if free and need_bytes > free:
        conflicts.append({
            "kind": "disk",
            "name": "磁盘空间不够",
            "detail": f"解开需要 {human_bytes(need_bytes)}，工作区所在磁盘只剩 {human_bytes(free)}",
            "action": "清出空间后再导",
        })

    return {
        "ok": True,
        "kind": FORMAT_ID,
        "manifest": man,
        "scripts": scripts,
        "sessions": sessions,
        "need_bytes": need_bytes,
        "free_bytes": free,
        "conflicts": conflicts,
        "warnings": warnings,
        "can_import": not conflicts,
    }


def apply(zip_path: str, workspace, store, overwrite: bool = False,
          appendix_scripts: Optional[List[dict]] = None,
          on_progress: Optional[Callable[[int, int], None]] = None) -> dict:
    """真导。有冲突时必须 `overwrite=True`，否则原样退回冲突清单。

    **动手之前重查一遍冲突**：查看与点确定之间隔着时间，这中间用户完全可能自己
    去删了/建了一个同名脚本。
    """
    if not _is_fieldpack(zip_path):
        return loose.apply(zip_path, workspace, overwrite=overwrite,
                           on_progress=on_progress)

    probe = inspect(zip_path, workspace, store, appendix_scripts)
    if not probe.get("ok"):
        return probe
    conflicts = probe["conflicts"]
    if conflicts and not overwrite:
        return {"ok": False, "error": "有冲突，先清理再导入",
                "conflicts": conflicts, "manifest": probe["manifest"]}
    # 磁盘不够是清不掉的，overwrite 也不能硬来
    for c in conflicts:
        if c["kind"] == "disk":
            return {"ok": False, "error": c["detail"], "conflicts": conflicts}

    removed: List[str] = []
    if overwrite:
        from bizcore.filecore.perf import trash
        for c in conflicts:
            if c["kind"] == "script":
                res = trash.move_to_trash(workspace, c["name"])
                if not res.get("ok"):
                    return {"ok": False,
                            "error": f"旧脚本「{c['name']}」挪不进回收站：{res.get('error')}",
                            "removed": removed}
                removed.append(f"脚本「{c['name']}」已移入回收站")
            elif c["kind"] == "session":
                store.delete_session(int(c["session_id"]))
                removed.append(f"录制任务「{c['name']}」已删除")

    scripts_root = os.path.abspath(workspace.scripts_dir)
    bodies_root = os.path.abspath(store.bodies_dir)
    os.makedirs(scripts_root, exist_ok=True)
    os.makedirs(bodies_root, exist_ok=True)

    n_files = 0
    payloads: List[dict] = []
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = [i.filename for i in zf.infolist() if not i.is_dir()]
            total = len(names)
            for i, name in enumerate(names):
                if name == MANIFEST_NAME:
                    continue
                if name.startswith(SESSIONS_PREFIX + "/"):
                    payloads.append(json.loads(zf.read(name).decode("utf-8")))
                    continue

                if name.startswith(SCRIPTS_PREFIX + "/"):
                    rel = safe_rel(name[len(SCRIPTS_PREFIX) + 1:])
                    root = scripts_root
                elif name.startswith(BODIES_PREFIX + "/"):
                    rel = safe_rel(name[len(BODIES_PREFIX) + 1:])
                    root = bodies_root
                else:
                    continue
                if not rel:
                    continue

                dest = os.path.join(root, *rel.split("/"))
                # 响应体是内容寻址的（文件名就是它的 sha256），已经有了就是同一份，
                # 不必再解一遍
                if root is bodies_root and os.path.exists(dest):
                    continue
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with zf.open(name) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out)
                n_files += 1
                if on_progress and (i % 50 == 0 or i == total - 1):
                    on_progress(i + 1, total)
    except (OSError, zipfile.BadZipFile, ValueError) as e:
        return {"ok": False, "error": f"解包失败：{e}", "removed": removed}

    imported_scripts = [s["name"] for s in probe["scripts"]]
    for name in imported_scripts:
        fix_permissions(os.path.join(scripts_root, name))

    # **录制与脚本的关系原样带过来**：一个包里好几份录制、好几个脚本时，
    # 谁配谁只有包里那一列说得清（脚本名与录制任务名压根不是一个串）。
    # 指向的脚本没跟着进来（只导了录制）就把这一列留空，不瞎指一个
    sessions_in: List[dict] = []
    for payload in payloads:
        sid = store.load_session(payload)
        want = ((payload.get("session") or {}).get("script_name") or "").strip()
        if want and want not in imported_scripts \
                and not os.path.isdir(os.path.join(scripts_root, want)):
            want = ""
        store.set_script(sid, want)
        sessions_in.append({"id": sid,
                            "name": (payload.get("session") or {}).get("name") or "",
                            "script": want})

    return {"ok": True, "kind": FORMAT_ID,
            "scripts": imported_scripts, "sessions": sessions_in,
            "n_files": n_files, "removed": removed,
            "warnings": probe.get("warnings", []),
            "manifest": probe["manifest"]}
