"""性能工作区里脚本与运行产物的摆放规则。

用户给的命令示例定下了命名：

    jmeter -n -t .../edit.jmx
                 -l .../250609_edit_300vu_01.jtl
                 -e -o .../250609_edit_300vu_01_report
                 -j .../250609_edit_300vu_01.log

即 `日期_脚本名_并发数vu_序号`，一次运行的四个产物同名不同后缀。这套命名照搬，
**但每个脚本给一个自己的目录**——十几个脚本各跑几十次，全堆在一层里没法看，
而按脚本分开之后"这个脚本跑过哪些"一眼就有：

    scripts/
    └── edit/
        ├── edit.jmx
        └── runs/
            ├── 250609_edit_300vu_01.jtl
            ├── 250609_edit_300vu_01.log
            └── 250609_edit_300vu_01_report/

**序号扫目录现算**，不记在别处：目录才是事实。同一天同并发再跑一次就是 `_02`，
中间删掉几次也不会撞名（取的是已用序号的最大值 +1，不是个数 +1）。
"""

from __future__ import annotations

import os
import re
import stat
import time
from typing import Dict, Iterable, List, Optional

RUNS_DIR = "runs"
# 历史副本。**跟 runs 平级放在脚本自己目录下**：脚本连同它的改动史是一件东西，
# 备份挪到别处的话，用户在 Finder 里拷走一个脚本目录就把历史丢了。
VERSIONS_DIR = "versions"

# 文件名里不能出现的字符。脚本名多半来自 jmx 文件名或录制任务名，
# 后者是用户随便起的（带空格、括号、斜杠都可能）。
_BAD = re.compile(r'[\\/:*?"<>|\s]+')

# 试跑产物的后缀。**试跑与压测的历史分开**（试跑是"验脚本对不对"，不是一次
# 压测结果），但序号也因此要**各数各的**——早先正则不认这个后缀，试跑的产物
# 一条都数不进"已用序号"，于是每次试跑都算出 01，第二次就撞上第一次那份 jtl，
# 而 JMeter 遇到已存在的 jtl 是**往后追加**，两次结果混进一个文件
TEST_SUFFIX = "_试跑"

# 250609_edit_300vu_01 / 250609_edit_1vu_01_试跑
_RUN_RE = re.compile(r"^(\d{6})_(.+)_(\d+)vu_(\d+)(%s)?$" % TEST_SUFFIX)


# 自动截图 = 报告目录名 + 这个后缀（见 `link.statistics_image_path`）
SHOT_SUFFIX = "_report_statistics.png"
PICTURE_EXTS = (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp", ".tif", ".tiff", ".emf", ".wmf")


def only_pictures(script_dir: str) -> bool:
    """脚本已经彻底删掉、目录里只剩替附表留着的截图（见 `trash.purge`）。它不算一个脚本。"""
    names = [n for _dir, _dirs, files in os.walk(script_dir) for n in files if n != ".DS_Store"]
    return bool(names) and all(n.lower().endswith(PICTURE_EXTS) for n in names)


def safe_name(name: str) -> str:
    """把任意名字收拾成能当文件名的形式。

    空格换下划线而不是删掉——`查询 列表` 删成 `查询列表` 会和另一个真叫
    `查询列表` 的脚本撞在一起，用下划线至少还能分开。
    """
    cleaned = _BAD.sub("_", str(name or "").strip()).strip("_.")
    return cleaned or "script"


def today_stamp() -> str:
    """yymmdd，与示例一致。"""
    return time.strftime("%y%m%d")


def has_jtl(path: str) -> bool:
    """JMeter 重建报告需要非空的普通结果文件。"""
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size > 0


class ScriptLayout:
    """一个脚本在工作区里的位置。"""

    def __init__(self, scripts_root: str, script_name: str):
        self.name = safe_name(script_name)
        self.dir = os.path.join(scripts_root, self.name)
        self.runs_dir = os.path.join(self.dir, RUNS_DIR)
        self.versions_dir = os.path.join(self.dir, VERSIONS_DIR)

    @property
    def jmx_path(self) -> str:
        return os.path.join(self.dir, f"{self.name}.jmx")

    def ensure(self) -> None:
        os.makedirs(self.runs_dir, exist_ok=True)

    def next_seq(self, date: str, vu: int, test: bool = False, taken: Iterable[str] = ()) -> int:
        """同一天、同并发下的下一个序号。

        取**已用序号的最大值 +1**，不是"跑过几次 +1"——中间删掉一次结果的话，
        按个数算会撞上还在的那个名字，把上一次的 jtl 覆盖掉。

        **试跑与压测各数各的**：两者的产物名不同（试跑带 `_试跑`），混着数会
        让试跑序号跳着走，看着像丢了几次。

        只剩截图的那次也算用过：结果彻底删掉后截图可能替附表留着，重用它的名字
        会把那张图盖掉。

        ``taken`` 是工作区之外还记着的运行名（附表记录、项目目录的副本、回收站），同样不能重用。
        """
        used = []
        for entry in [*(os.listdir(self.runs_dir) if os.path.isdir(self.runs_dir) else []), *taken]:
            stem = next((entry[:-len(x)] for x in ("_report", SHOT_SUFFIX) if entry.endswith(x)),
                        os.path.splitext(entry)[0])
            m = _RUN_RE.match(entry) or _RUN_RE.match(stem)     # 脚本名可以带点，``taken`` 给的是完整运行名
            if (m and m.group(1) == date and m.group(2) == self.name
                    and int(m.group(3)) == vu
                    and bool(m.group(5)) == bool(test)):
                used.append(int(m.group(4)))
        return (max(used) + 1) if used else 1

    def run_name(self, date: str, vu: int, seq: int, test: bool = False) -> str:
        return f"{date}_{self.name}_{vu}vu_{seq:02d}" + (TEST_SUFFIX if test else "")

    def run_paths(self, run_name: str) -> Dict[str, str]:
        """一次运行的四个路径。jmx 是输入，其余三个是产物。"""
        base = os.path.join(self.runs_dir, run_name)
        return {
            "jmx": self.jmx_path,
            "jtl": f"{base}.jtl",
            "report": f"{base}_report",
            "log": f"{base}.log",
        }

    def report_source(self, run_name: str) -> Dict[str, str]:
        """定位重建报告所需的压测产物。路径必须直接归属当前脚本的 runs 目录。"""
        match = _RUN_RE.fullmatch(run_name)
        if not match or match.group(2) != self.name or match.group(5):
            raise ValueError("请选择这个脚本的一次正式压测")
        paths = self.run_paths(run_name)
        for path in (self.runs_dir, paths["jtl"], paths["report"]):
            if os.path.normcase(os.path.realpath(path)) != os.path.normcase(os.path.abspath(path)):
                raise ValueError("运行产物路径包含链接，请将产物放在工作区的运行目录里")
        if not has_jtl(paths["jtl"]):
            raise ValueError("这次运行的 JTL 不存在或为空")
        if os.path.lexists(paths["report"]) and not os.path.isdir(paths["report"]):
            raise ValueError("报告输出路径已被文件占用")
        return {key: paths[key] for key in ("jtl", "report")}

    def list_runs(self, test: Optional[bool] = False) -> List[dict]:
        """这个脚本跑过哪些。**以目录为准**，不依赖库——用户手工删了结果，
        界面上就该跟着不见，而不是留一条点开报错的记录。

        `test=False`(默认) 只列压测，`True` 只列试跑，`None` 两种都列。
        **默认把试跑排除在外**：它验的是"脚本对不对"，不是一次压测结果，混进
        压测历史会让人误当成一次有效的压测（1 并发跑一遍的数据）。但试跑本身
        也要能看、能删，所以留一个口子，不是硬编码地丢掉。
        """
        if not os.path.isdir(self.runs_dir):
            return []
        seen: Dict[str, dict] = {}
        for entry in sorted(os.listdir(self.runs_dir)):
            full = os.path.join(self.runs_dir, entry)
            stem = entry[:-len("_report")] if entry.endswith("_report") else os.path.splitext(entry)[0]
            m0 = _RUN_RE.match(stem)
            if not m0 or (test is not None and bool(m0.group(5)) != bool(test)):
                continue
            item = seen.setdefault(stem, {
                "run_name": stem, "jtl": "", "report": "", "log": "", "at": 0,
            })
            if entry.endswith("_report") and os.path.isdir(full):
                item["report"] = full
            elif entry.endswith(".jtl"):
                item["jtl"] = full
            elif entry.endswith(".log"):
                item["log"] = full
            try:
                item["at"] = max(item["at"], os.path.getmtime(full))
            except OSError:
                pass
        out = list(seen.values())
        for it in out:
            m = _RUN_RE.match(it["run_name"])
            if m:
                it["date"], it["vu"], it["seq"] = m.group(1), int(m.group(3)), int(m.group(4))
            report = it["report"]
            it["has_report"] = bool(report and os.path.isfile(os.path.join(report, "index.html")))
            it["has_statistics"] = bool(report and os.path.isfile(os.path.join(report, "statistics.json")))
            it["has_jtl"] = has_jtl(it["jtl"])
        # 倒序：新的在前。mtime 相同时接着比日期与序号——裸产物包整个拷进来时
        # 一批文件的 mtime 是一样的，只按 mtime 排就会退回 listdir 的字母序，
        # `_01` 排到 `_02` 前面（Mac 上这批文件 mtime 恰好不同，碰巧是对的）。
        out.sort(key=lambda x: (x["at"], x.get("date", ""), x.get("seq", 0)), reverse=True)
        return out


def list_scripts(scripts_root: str) -> List[dict]:
    """工作区里有哪些脚本，**最近改过的排前面**。

    `mtime` 取 jmx 自己的修改时间（没有 jmx 就取目录的）：调脚本是"改设置、
    重导一次、去跑"反复走的循环，而脚本名多半是 `录制_2026-08-12_10_43` 这种
    ——按名字排的话，刚导出的那份混在一堆同样叫"录制_…"的里面，人得靠记日期
    去认。**"我刚改的是哪一份"是挑脚本时唯一真正用得上的线索**，所以它既要
    显示、也要拿来排序。

    不用目录的 mtime 当主判据：跑一次压测会往 `runs/` 里写东西，目录时间跟着
    变，于是"改过"和"跑过"分不开，而这两件事在运行页上是两条不同的信息。
    """
    if not os.path.isdir(scripts_root):
        return []
    out = []
    for name in sorted(os.listdir(scripts_root)):
        d = os.path.join(scripts_root, name)
        if not os.path.isdir(d) or only_pictures(d):
            continue
        layout = ScriptLayout(scripts_root, name)
        runs = layout.list_runs()
        jmx = layout.jmx_path if os.path.isfile(layout.jmx_path) else ""
        try:
            mtime = os.path.getmtime(jmx or d)
        except OSError:
            mtime = 0
        out.append({
            "name": name,
            "dir": d,
            "jmx": jmx,
            "mtime": mtime,
            "n_runs": len(runs),
            "last_run": runs[0]["run_name"] if runs else "",
            "last_at": runs[0]["at"] if runs else 0,
        })
    out.sort(key=lambda s: -s["mtime"])
    return out
