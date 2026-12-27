"""导出现场包。

**一个包装多少东西由用户圈**：一次现场测试常常录好几段（登录一段、业务几段），
一段录制也常导出好几个 jmx（拆成不同场景分别压）。所以脚本与录制都是**清单**，
不是"一个脚本配一次录制"。

包里的目录形状：

    manifest.json
    scripts/<脚本名>/…            圈中的每个脚本各一份，整个目录原样
    traffic/sessions/<源id>.json  圈中的每次录制各一份
    traffic/bodies/xx/<sha256>    响应体，内容寻址，多次录制共用同一份不会重复装
"""

from __future__ import annotations

import json
import os
import platform
import socket
import time
import zipfile
from typing import Callable, Dict, Iterable, List, Optional

FORMAT_ID = "websubmit-fieldpack"
FORMAT_VERSION = 1

MANIFEST_NAME = "manifest.json"
SCRIPTS_PREFIX = "scripts"
SESSIONS_PREFIX = "traffic/sessions"
BODIES_PREFIX = "traffic/bodies"

# 压缩等级。jtl 是文本，压得很实（实测十来倍）；HTML 报告里的 js 同理。
# 但**别用最高等级**：几百 MB 的 jtl 用 9 级要多花好几倍时间，换来的体积差
# 不到一成，而这一步用户是干等着的。
_COMPRESS_LEVEL = 6

# 不进包的东西：系统自己生成的垃圾，带过去只会在对面也长一份
_JUNK = (".DS_Store", "Thumbs.db")


def _junk(name: str) -> bool:
    return name in _JUNK or name.startswith("._")


def suggest_name(scripts: Iterable[str]) -> str:
    names = [s for s in scripts if s]
    stem = names[0] if len(names) == 1 else f"{len(names)}个脚本"
    return f"现场包_{stem}_{time.strftime('%y%m%d_%H%M')}.zip"


def _collect_script_files(script_dir: str, with_jtl: bool) -> List[dict]:
    """一个脚本目录里要装进包的文件。

    `with_jtl=False` 时跳过 jtl 本身——统计数据在 HTML 报告的 `statistics.json`
    里，做附表够用，而 jtl 动辄几百 MB。**但要说清楚代价**：jtl 没了就再也换不了
    别的统计口径，所以默认是带的。
    """
    out: List[dict] = []
    for dirpath, dirs, names in os.walk(script_dir):
        dirs[:] = [d for d in dirs if not _junk(d)]
        for n in names:
            if _junk(n):
                continue
            if not with_jtl and n.lower().endswith(".jtl"):
                continue
            full = os.path.join(dirpath, n)
            rel = os.path.relpath(full, script_dir).replace(os.sep, "/")
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            out.append({"path": full, "rel": rel, "size": size})
    return out


def _run_names(script_dir: str) -> List[str]:
    runs_dir = os.path.join(script_dir, "runs")
    if not os.path.isdir(runs_dir):
        return []
    names = set()
    for n in os.listdir(runs_dir):
        if _junk(n):
            continue
        stem = n[:-len("_report")] if n.endswith("_report") else os.path.splitext(n)[0]
        # `.plan.json` 的 splitext 只剥掉 .json，还剩一截
        if stem.endswith(".plan"):
            stem = stem[:-len(".plan")]
        if stem:
            names.add(stem)
    return sorted(names)


def plan(workspace, store, scripts: List[str], session_ids: List[int],
         with_jtl: bool = True) -> dict:
    """先算一遍：要装哪些东西、多大。**导出前摆给用户看**——包可能几个 G，
    点下去才发现要等十分钟、磁盘还不够，比事先说一句糟得多。

    圈中的东西有找不到的（脚本被删了、录制被删了）**照样往下走，只是报出来**：
    为一条已经不在的记录把整次导出拦掉，用户还得回去把它取消勾选再来一遍。
    """
    items: List[dict] = []
    missing: List[str] = []
    total = 0
    for name in scripts or []:
        script_dir = os.path.join(workspace.scripts_dir, name)
        if not os.path.isdir(script_dir):
            missing.append(f"脚本「{name}」已经不在工作区里了")
            continue
        files = _collect_script_files(script_dir, with_jtl)
        size = sum(f["size"] for f in files)
        jtl_bytes = sum(f["size"] for f in files if f["rel"].lower().endswith(".jtl"))
        total += size
        items.append({"name": name, "n_files": len(files), "bytes": size,
                      "jtl_bytes": jtl_bytes, "n_runs": len(_run_names(script_dir))})

    sessions: List[dict] = []
    seen_bodies = set()
    bodies_bytes = 0
    for sid in session_ids or []:
        dumped = store.dump_session(int(sid))
        if not dumped:
            missing.append(f"录制任务 #{sid} 已经不在了")
            continue
        n_bodies = 0
        for b in store.body_files(int(sid)):
            if b["rel"] in seen_bodies:
                continue
            p = store.body_file_path(b["rel"])
            if os.path.isfile(p):
                seen_bodies.add(b["rel"])
                n_bodies += 1
                bodies_bytes += os.path.getsize(p)
        sessions.append(_session_brief(dumped, n_bodies))
    total += bodies_bytes

    return {
        "ok": True,
        "scripts": items,
        "sessions": sessions,
        "missing": missing,
        "bytes": total,
        "bodies_bytes": bodies_bytes,
        "jtl_bytes": sum(i["jtl_bytes"] for i in items),
        "suggest_name": suggest_name([i["name"] for i in items]),
    }


def export(workspace, store, scripts: List[str], session_ids: List[int],
           dest_path: str, with_jtl: bool = True,
           on_progress: Optional[Callable[[int, int], None]] = None) -> dict:
    """把圈中的脚本与录制打成一个包。

    **先写临时文件再改名**：几个 G 的包写到一半断电/磁盘满，留下的半截文件跟
    完整的长得一模一样，等对面导入时才炸——而那时人已经带着这个包出差了。
    """
    script_files: Dict[str, List[dict]] = {}
    missing: List[str] = []
    for name in scripts or []:
        script_dir = os.path.join(workspace.scripts_dir, name)
        if not os.path.isdir(script_dir):
            missing.append(f"脚本「{name}」已经不在工作区里了")
            continue
        script_files[name] = _collect_script_files(script_dir, with_jtl)

    dumps: Dict[int, dict] = {}
    bodies: List[dict] = []
    seen_bodies = set()
    for sid in session_ids or []:
        dumped = store.dump_session(int(sid))
        if not dumped:
            missing.append(f"录制任务 #{sid} 已经不在了")
            continue
        dumps[int(sid)] = dumped
        for b in store.body_files(int(sid)):
            if b["rel"] in seen_bodies:
                continue
            full = store.body_file_path(b["rel"])
            if os.path.isfile(full):
                seen_bodies.add(b["rel"])
                bodies.append({"path": full, "rel": b["rel"]})

    if not script_files and not dumps:
        return {"ok": False, "error": "没有可导出的内容", "missing": missing}

    total_steps = sum(len(v) for v in script_files.values()) + len(bodies) + len(dumps) + 1
    done = 0

    def step():
        nonlocal done
        done += 1
        if on_progress:
            on_progress(done, total_steps)

    tmp = dest_path + ".part"
    os.makedirs(os.path.dirname(os.path.abspath(dest_path)) or ".", exist_ok=True)
    manifest: dict = {}
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED,
                             compresslevel=_COMPRESS_LEVEL, allowZip64=True) as zf:
            for name, files in script_files.items():
                for f in files:
                    zf.write(f["path"], f"{SCRIPTS_PREFIX}/{name}/{f['rel']}")
                    step()
            for b in bodies:
                zf.write(b["path"], f"{BODIES_PREFIX}/{b['rel']}")
                step()
            for sid, dumped in dumps.items():
                zf.writestr(f"{SESSIONS_PREFIX}/{sid}.json",
                            json.dumps(dumped, ensure_ascii=False))
                step()

            manifest = {
                "format": FORMAT_ID,
                "version": FORMAT_VERSION,
                "created_at": time.time(),
                "from": {
                    "host": socket.gethostname(),
                    "platform": platform.platform(),
                },
                "with_jtl": with_jtl,
                "scripts": [
                    {
                        "name": name,
                        "n_files": len(files),
                        "bytes": sum(f["size"] for f in files),
                        "runs": _run_names(os.path.join(workspace.scripts_dir, name)),
                    }
                    for name, files in script_files.items()
                ],
                "sessions": [
                    _session_brief(d, sum(1 for b in store.body_files(sid)))
                    for sid, d in dumps.items()
                ],
                "missing": missing,
            }
            zf.writestr(MANIFEST_NAME, json.dumps(manifest, ensure_ascii=False, indent=2))
            step()
    except (OSError, zipfile.BadZipFile) as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return {"ok": False, "error": f"打包失败：{e}"}

    try:
        os.replace(tmp, dest_path)
    except OSError as e:
        return {"ok": False, "error": f"写不到目标位置：{e}"}

    return {"ok": True, "path": dest_path, "bytes": os.path.getsize(dest_path),
            "manifest": manifest, "missing": missing}


def _session_brief(dumped: dict, n_bodies: int) -> dict:
    sess = dumped.get("session") or {}
    return {
        "id_at_source": sess.get("id"),
        "name": sess.get("name") or "",
        # **哪次录制导出成了哪个脚本，是包里最要紧的一条关系**：一个包里好几份
        # 录制、好几个脚本时，对面靠它才知道"这个脚本要改，该翻哪一份录制"
        "script_name": sess.get("script_name") or "",
        "target_url": sess.get("target_url") or "",
        "started_at": sess.get("started_at"),
        "n_requests": len(dumped.get("requests") or []),
        "n_transactions": len(dumped.get("transactions") or []),
        "n_bodies": n_bodies,
    }
