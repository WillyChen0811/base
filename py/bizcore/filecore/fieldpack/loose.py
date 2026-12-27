"""裸产物包：现场机上直接拷出来打的一个 zip，里面就是 jmx 与跑出来的产物。

现场包（`pack.py` 导出的那种）带 manifest、带原始录制；而实际收到的另一种包是
**人自己在现场把 JMeter 的产物拷出来打的**——只有 jmx、jtl、log 与 HTML 报告，
平铺在一个目录里，没有 manifest，也没有录制。

**这种照收**（用户定的：缺原始录制没关系，能快速导入、整理成记录就行）。少了
录制的代价说清楚就行：这些脚本回来**只能跑，不能重新提变量再导一次 jmx**——
那要靠原始请求，而它不在包里。做附表要的东西倒是一件不少，statistics.json 就在
HTML 报告目录里。

**认包不看目录结构，只看文件名。** 这种包的形状什么样都有：平铺一层、套一个顶层
目录、或者干脆是从工作区拷出来的 `scripts/<名>/runs/…`。而 JMeter 产物的命名是
我们自己定死的（`日期_脚本名_并发vu_序号`，见 `perf/layout.py`），按名字认反而
处处都对，还顺带能把运行归到它该属于的那个脚本底下。

**冲突判定精确到文件，不像现场包那样整份脚本删掉重来。** 那边包里带的是整个脚本
目录（本机那份留着也没用）；这边可能只带一次运行——为了补一次运行，把本机跑过
几十次的脚本连同历史一起挪进回收站，代价与收益完全不成比例。

`.plan.json`（起跑那一刻记下的并发与时长）多半不在包里，**不给它造一份假的**：
`perf/runmeta.py` 早就有存量运行的退路（并发从运行名解析，时长按 jtl 首末采样
跨度推，并标 `estimated`）。造一份假的等于把推算出来的数说成是当初设的。

**单个 `.jmx` 文件也走这里**，当成"只装了这一个 jmx 的包"：手里只有一份别处
写好的脚本时，先打成 zip 再导是白折腾；而撞名检查、覆盖前留副本、落到
`scripts/<名>/<名>.jmx` 这些，跟包里带的 jmx 完全是同一套。
"""

from __future__ import annotations

import contextlib
import os
import shutil
import zipfile
from typing import Callable, Dict, List, Optional, Tuple

from bizcore.filecore.perf.layout import TEST_SUFFIX, ScriptLayout, _RUN_RE, safe_name

from .paths import fix_permissions, human_bytes, safe_rel

# 这个"包格式"没有版本号也没有 manifest——它压根不是我们导出的东西。
# 用一个标识让上层与界面认得出走的是哪条路
FORMAT_ID = "jmeter-artifacts"

_REPORT_SUFFIX = "_report"
# 一次运行在 runs/ 下可能出现的后缀。`.plan.json` 要排在 `.json` 之前认，
# splitext 只剥得掉最后那一节
_RUN_SUFFIXES = (".plan.json", ".jtl", ".log", ".png", ".jpg", ".jpeg")

_JUNK = (".DS_Store", "Thumbs.db")


def is_bare_jmx(path: str) -> bool:
    """选的是一个 jmx 文件本身，而不是 zip。"""
    return path.lower().endswith(".jmx") and os.path.isfile(path)


def _junk(name: str) -> bool:
    base = name.rsplit("/", 1)[-1]
    return base in _JUNK or base.startswith("._")


def _run_target(run_name: str) -> Optional[Tuple[str, str]]:
    """运行名 → (脚本名, 收拾过的运行名)，不是运行名就返回 None。

    脚本名要过 `safe_name`（现场那台机器上的名字可能带空格），而运行名里也嵌着
    同一个名字——**两处必须一起改**：`next_seq` 是拿运行名里那一段跟目录名比的，
    对不上的话，以后在这个脚本上新跑一次会从 `_01` 重新数起，**直接覆盖导进来
    的那份 jtl**。
    """
    m = _RUN_RE.match(run_name)
    if not m:
        return None
    date, raw, vu, seq, test = m.group(1), m.group(2), m.group(3), m.group(4), m.group(5)
    script = safe_name(raw)
    fixed = f"{date}_{script}_{vu}vu_{seq}" + (TEST_SUFFIX if test else "")
    return script, fixed


def _classify(rel: str) -> Optional[dict]:
    """包里的一条路径 → 它是什么、该落到工作区的哪里。

    认不出来的返回 None（连同它一起报给用户，别让人以为包里的东西全进来了）。
    """
    parts = rel.split("/")

    # HTML 报告：整个 `<运行名>_report/` 目录连同里头几千个文件一起搬
    for i, part in enumerate(parts[:-1]):
        if not part.endswith(_REPORT_SUFFIX):
            continue
        target = _run_target(part[:-len(_REPORT_SUFFIX)])
        if not target:
            continue
        script, run = target
        inner = "/".join(parts[i + 1:])
        return {"kind": "report", "script": script, "run": run,
                "dest": f"{script}/runs/{run}{_REPORT_SUFFIX}/{inner}"}

    base = parts[-1]
    low = base.lower()

    if low.endswith(".jmx"):
        script = safe_name(base[:-len(".jmx")])
        return {"kind": "jmx", "script": script, "run": "",
                "dest": f"{script}/{script}.jmx"}

    for suffix in _RUN_SUFFIXES:
        if not low.endswith(suffix):
            continue
        target = _run_target(base[:-len(suffix)])
        if not target:
            return None
        script, run = target
        return {"kind": "run", "script": script, "run": run,
                "dest": f"{script}/runs/{run}{suffix}"}

    return None


def scan(zip_path: str) -> dict:
    """包里有哪些脚本、哪些运行。**只读 zip 的目录表，不解压。**

    `zip_path` 是单个 jmx 时，就当包里只有它这一条。
    """
    if is_bare_jmx(zip_path):
        try:
            entries = [(os.path.basename(zip_path), os.path.getsize(zip_path))]
        except OSError as e:
            return {"ok": False, "error": f"脚本读不了：{e}"}
    else:
        try:
            with zipfile.ZipFile(zip_path) as zf:
                entries = [(e.filename, e.file_size)
                           for e in zf.infolist() if not e.is_dir()]
        except (OSError, zipfile.BadZipFile) as e:
            return {"ok": False, "error": f"包打不开，可能没传完整：{e}"}

    scripts: Dict[str, dict] = {}
    plan: List[dict] = []
    skipped: List[str] = []
    need_bytes = 0

    for filename, file_size in entries:
        rel = safe_rel(filename)
        if rel is None:
            # 路径越界（`../…` 或绝对路径）。丢掉是对的，但要报出来——
            # 静默丢的话，用户以为包里的东西全进来了
            skipped.append(filename)
            continue
        if _junk(rel):
            continue
        item = _classify(rel)
        if not item:
            skipped.append(rel)
            continue

        s = scripts.setdefault(item["script"],
                               {"name": item["script"], "has_jmx": False,
                                "bytes": 0, "runs": {}})
        s["bytes"] += file_size
        need_bytes += file_size
        if item["kind"] == "jmx":
            if s["has_jmx"]:
                # 同一个脚本名的 jmx 在包里出现了两遍（多半是拷了两份）。
                # 先来的那份为准，后来的报出来——悄悄挑一份的话，用户拿到的
                # 是哪一份完全看运气
                skipped.append(rel)
                s["bytes"] -= file_size
                need_bytes -= file_size
                continue
            s["has_jmx"] = True
        else:
            run = s["runs"].setdefault(item["run"],
                                       {"run_name": item["run"], "bytes": 0,
                                        "has_jtl": False, "has_report": False})
            run["bytes"] += file_size
            if item["kind"] == "report":
                run["has_report"] = True
            elif rel.lower().endswith(".jtl"):
                run["has_jtl"] = True

        plan.append({"src": filename, **item})

    out = []
    for s in sorted(scripts.values(), key=lambda x: x["name"]):
        runs = sorted(s["runs"].values(), key=lambda r: r["run_name"])
        out.append({"name": s["name"], "has_jmx": s["has_jmx"],
                    "bytes": s["bytes"], "runs": runs})
    return {"ok": True, "scripts": out, "plan": plan,
            "skipped": skipped, "need_bytes": need_bytes}


def _looks_like_pack(scripts: List[dict]) -> bool:
    return any(s["has_jmx"] or s["runs"] for s in scripts)


def inspect(zip_path: str, workspace) -> dict:
    """看看这个包里有什么、跟本机撞了什么。**只读，什么都不改。**"""
    if not os.path.isfile(zip_path):
        return {"ok": False, "error": f"文件不存在：{zip_path}"}

    res = scan(zip_path)
    if not res.get("ok"):
        return res
    scripts = res["scripts"]
    if not _looks_like_pack(scripts):
        return {"ok": False,
                "error": "这个包里没找到 JMeter 的脚本或运行结果（认的是 .jmx，"
                         "以及 `日期_脚本名_并发vu_序号` 那套产物名）"}

    conflicts: List[dict] = []
    warnings: List[dict] = []

    for s in scripts:
        layout = ScriptLayout(workspace.scripts_dir, s["name"])
        if s["has_jmx"] and os.path.isfile(layout.jmx_path):
            conflicts.append({
                "kind": "jmx",
                "name": s["name"],
                "detail": "本机已有同名脚本的 jmx，导入会覆盖它",
                "action": "覆盖（覆盖前自动留一份历史副本，可还原）",
            })
        have = {r["run_name"] for r in layout.list_runs(test=None)}
        for r in s["runs"]:
            if r["run_name"] in have:
                conflicts.append({
                    "kind": "run",
                    "name": f"{s['name']} / {r['run_name']}",
                    "script": s["name"],
                    "run_name": r["run_name"],
                    "detail": "本机已经有这次运行的结果了",
                    "action": "覆盖（旧的那次先进回收站，可还原）",
                })
        if not s["has_jmx"]:
            warnings.append({
                "kind": "no_jmx",
                "detail": f"「{s['name']}」只有跑出来的结果、没有 jmx："
                          f"能看报告、能做附表，但不能再跑，也不能改。",
            })
        if s["has_jmx"] and not s["runs"]:
            warnings.append({
                "kind": "no_runs",
                "detail": f"「{s['name']}」只有脚本、没有跑出来的结果，"
                          f"做附表要先在这台机器上跑一次。",
            })

    warnings.append({
        "kind": "no_traffic",
        "detail": "导进来的脚本没有原始录制，所以只能跑、不能重新提变量"
                  "再导一次 jmx（那要靠录到的请求）。要改就在 JMeter 里直接改。",
    })
    if res["skipped"]:
        head = "、".join(os.path.basename(p) for p in res["skipped"][:3])
        more = f" 等 {len(res['skipped'])} 个" if len(res["skipped"]) > 3 else ""
        warnings.append({
            "kind": "skipped",
            "detail": f"包里这些认不出是什么，不会导进来：{head}{more}",
        })

    free = 0
    try:
        free = shutil.disk_usage(workspace.root).free
    except OSError:
        pass
    if free and res["need_bytes"] > free:
        conflicts.append({
            "kind": "disk",
            "name": "磁盘空间不够",
            "detail": f"解开需要 {human_bytes(res['need_bytes'])}，"
                      f"工作区所在磁盘只剩 {human_bytes(free)}",
            "action": "清出空间后再导",
        })

    n_runs = sum(len(s["runs"]) for s in scripts)
    return {
        "ok": True,
        "kind": FORMAT_ID,
        "manifest": {"format": FORMAT_ID},
        "scripts": scripts,
        "sessions": [],
        "n_runs": n_runs,
        "skipped": res["skipped"],
        "need_bytes": res["need_bytes"],
        "free_bytes": free,
        "conflicts": conflicts,
        "warnings": warnings,
        "can_import": not conflicts,
    }


def apply(zip_path: str, workspace, overwrite: bool = False,
          on_progress: Optional[Callable[[int, int], None]] = None) -> dict:
    """真导。有冲突时必须 `overwrite=True`，否则原样退回冲突清单。

    **动手之前重查一遍冲突**：查看与点确定之间隔着时间，这中间用户完全可能自己
    又跑了一次、导了个同名脚本进来。
    """
    probe = inspect(zip_path, workspace)
    if not probe.get("ok"):
        return probe
    conflicts = probe["conflicts"]
    if conflicts and not overwrite:
        return {"ok": False, "error": "有冲突，先清理再导入", "conflicts": conflicts}
    # 磁盘不够是清不掉的，overwrite 也不能硬来
    for c in conflicts:
        if c["kind"] == "disk":
            return {"ok": False, "error": c["detail"], "conflicts": conflicts}

    removed: List[str] = []
    if overwrite:
        from bizcore.filecore.perf import history, trash
        for c in conflicts:
            if c["kind"] == "jmx":
                layout = ScriptLayout(workspace.scripts_dir, c["name"])
                kept = history.snapshot(layout, "导入覆盖前")
                if kept.get("saved"):
                    removed.append(f"脚本「{c['name']}」的 jmx 已存一份副本"
                                   f"（{kept['version']}）")
            elif c["kind"] == "run":
                res = trash.move_run_to_trash(workspace, c["script"], c["run_name"])
                if not res.get("ok"):
                    return {"ok": False,
                            "error": f"旧的那次运行「{c['run_name']}」挪不进回收站："
                                     f"{res.get('error')}",
                            "removed": removed}
                removed.append(f"运行「{c['run_name']}」已移入回收站")

    scan_res = scan(zip_path)
    if not scan_res.get("ok"):
        return scan_res

    scripts_root = os.path.abspath(workspace.scripts_dir)
    os.makedirs(scripts_root, exist_ok=True)

    n_files = 0
    plan = scan_res["plan"]
    total = len(plan)
    bare = is_bare_jmx(zip_path)
    try:
        with contextlib.ExitStack() as stack:
            zf = None if bare else stack.enter_context(zipfile.ZipFile(zip_path))
            for i, item in enumerate(plan):
                rel = safe_rel(item["dest"])
                if not rel:
                    continue
                dest = os.path.join(scripts_root, *rel.split("/"))
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                if bare:
                    shutil.copyfile(zip_path, dest)
                else:
                    with zf.open(item["src"]) as src, open(dest, "wb") as out:
                        shutil.copyfileobj(src, out)
                n_files += 1
                if on_progress and (i % 50 == 0 or i == total - 1):
                    on_progress(i + 1, total)
    except (OSError, zipfile.BadZipFile) as e:
        return {"ok": False, "error": f"解包失败：{e}", "removed": removed}

    names = [s["name"] for s in scan_res["scripts"]]
    for name in names:
        fix_permissions(os.path.join(scripts_root, name))

    runs = [{"script": s["name"], "run_name": r["run_name"]}
            for s in scan_res["scripts"] for r in s["runs"]]
    return {"ok": True, "kind": FORMAT_ID, "scripts": names, "runs": runs,
            "sessions": [], "n_files": n_files, "removed": removed,
            "warnings": probe.get("warnings", []),
            "manifest": probe["manifest"]}
