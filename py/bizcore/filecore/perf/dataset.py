"""脚本的数据文件：账号、密码这些要一行一个换着用的值。

    scripts/<脚本名>/
    ├── <脚本名>.jmx
    ├── data/               ← 这里
    │   └── 账号.csv
    └── runs/

参数化分两种取值方式，**分工很清楚**：

    固定值    整场压测都用同一个值（关键词、分页大小）—— 进「用户定义的变量」
    数据文件  每个线程每轮取一行（账号、密码）—— 进「CSV 数据文件设置」

压测用同一个账号登录几百次，本身就是个错的场景：不少系统会把上一次的会话踢掉，
有的还会触发风控，压出来的数根本不是业务的真实表现。

三条：

- **放脚本目录底下,jmx 里写相对路径 `./data/xxx.csv`**。JMeter 解析相对路径是
  以 jmx 文件所在目录为基准,所以整个脚本目录拷到别处(传档、拷到 Windows 压测机)
  照样跑得起来。写绝对路径的话换台机器就找不到文件,而 JMeter 报的是
  "File not found"——看不出是路径问题还是文件真没了。
- **Excel 进来一律转成 csv**。JMeter 只认分隔符文件;而且客户给的 xlsx 里常有
  合并单元格、多个 sheet,转的时候当场就能看出取到的是不是那一列。
  读表走 `shared/parsers/sheet_reader`(两端共用那一份,不再各写一遍)。
- **表头就是变量名**。CSV 数据文件设置的 `variableNames` 按列序对应,所以
  第一行必须是变量名(`ignoreFirstLine=true`),不能让用户在两处各写一遍列名——
  写岔了的症状是变量取到了隔壁那一列的值,脚本照跑,数据全错。
"""

from __future__ import annotations

import csv
import io
import os
import re
import shutil
from typing import Dict, Iterable, List, Optional

DATA_DIR = "data"
# jmx 里写的路径前缀（相对 jmx 所在目录）
REL_PREFIX = f"./{DATA_DIR}/"

# 「按规则生成」最多生成多少行。一千万行实测约 6 秒、220MB——再多就该改用
# JMeter 自己的计数器/函数了（见 generate 的说明），不是给它更大的数
MAX_GENERATE_ROWS = 10_000_000

_BAD = re.compile(r'[\\/:*?"<>|]+')
# 变量名只认 JMeter 里能直接 ${} 引用的形状
_VAR_OK = re.compile(r"^[0-9a-zA-Z_一-龥]+$")


def data_dir(script_dir: str) -> str:
    return os.path.join(script_dir, DATA_DIR)


def _check_columns(columns: Iterable[str], strict: bool = False) -> str:
    """列名过不了这一关就返回一句人话，过了返回空串。

    **表头就是变量名**（见模块开头），所以进来的两条路都得过这一道：`write_csv`
    （手打生成的、Excel 转过来的）与 `import_file` 的 csv 分支。原先只有前者有，
    客户直接给一份列名带空格或短横线的 csv 就整份原样收下——`variableNames` 照样
    挂得上去、脚本照跑，可 `${用户 名}` 在 JMeter 里根本引用不到：**数据全错，
    而界面上一点迹象都没有**，正是这个模块反复要避开的那一类。

    **不静默改名**：替他把「用户 名」改成「用户_名」，他在参数表里就对不上了。

    `strict=True` 是给 csv 分支用的：那条路**原样拷贝文件**，落盘的表头仍是
    `user , pwd` 这个样子，`list_files` 读回来带着空格、`variableNames` 也就带着
    空格挂进 jmx，`${pwd}` 在 JMeter 里照样引用不到——**正是这道闸要堵的症状**。
    所以那边连"strip 之后才合格"的也得拦。`write_csv` 不用：它是重写一遍，
    `csv.writer` 落盘的就是传进来的这份列名。
    """
    bad = [str(c) for c in columns
           if not _VAR_OK.match(str(c or "") if strict else str(c or "").strip())]
    if bad:
        return f"这些列名在 JMeter 里没法当变量用：{'、'.join(bad)}"
    return ""


def safe_file(name: str) -> str:
    """文件名收拾一下，并保证 .csv 后缀。"""
    stem = _BAD.sub("_", str(name or "").strip()).strip("._") or "数据"
    if stem.lower().endswith(".csv"):
        stem = stem[:-4]
    return f"{stem}.csv"


def list_files(script_dir: str) -> List[dict]:
    """这个脚本有哪些数据文件，各有哪些列、多少行。**以目录为准**，不记在别处。"""
    root = data_dir(script_dir)
    if not os.path.isdir(root):
        return []
    out = []
    for name in sorted(os.listdir(root)):
        if not name.lower().endswith(".csv"):
            continue
        path = os.path.join(root, name)
        head = read_csv(path, limit=1)
        n = count_rows(path)
        out.append({
            "name": name,
            "path": path,
            "rel": REL_PREFIX + name,
            "columns": head.get("columns") or [],
            "n_rows": n,
        })
    return out


def read_csv(path: str, limit: int = 20) -> dict:
    """读表头 + 前几行（预览用）。"""
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            rows = []
            columns = next(reader, []) or []
            for i, row in enumerate(reader):
                if i >= limit:
                    break
                rows.append(row)
        return {"ok": True, "columns": columns, "rows": rows}
    except OSError as e:
        return {"ok": False, "error": f"读不了：{e}", "columns": [], "rows": []}
    except UnicodeDecodeError:
        # **中国客户给的 csv 多半是 GBK**：从 Excel 点「另存为 → CSV(逗号分隔)」
        # 出来的就是它。原先这个异常没人接，一路抛穿 RPC——用户看到的是一句
        # 英文的 codec 报错，完全猜不到该回 Excel 里改存 UTF-8
        return {"ok": False, "columns": [], "rows": [],
                "error": "这个 csv 不是 UTF-8 编码（多半是 Excel 存出来的 GBK）。"
                         "请在 Excel 里另存为「CSV UTF-8(逗号分隔)」，或者直接把 "
                         "xlsx 拖进来——Excel 我们自己转。"}


def count_rows(path: str) -> int:
    """数据行数（不含表头）。"""
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            return max(0, sum(1 for _ in f) - 1)
    except OSError:
        return 0


def write_csv(script_dir: str, name: str, columns: List[str],
              rows: Iterable[List[str]]) -> dict:
    """落一份 csv 到脚本的 data 目录。**UTF-8 带 BOM**——客户多半用 Excel 打开
    核对，不带 BOM 的中文在 Excel 里是乱码，然后他会以为我们生成错了。

    **一次性写盘**：整份内容先在内存里拼好，最后一次 `write` 落盘。逐行往硬盘写
    上千万次没必要，也更容易在中途出岔子留下半份文件。

    内存里拼的是**文本**不是 list：一千万行的 list（一行一个 list 对象、每格一个
    str）要 2 GB 上下，而同样的内容拼成文本只有 230MB 左右。

    `rows` 收迭代器，所以行数是拼的时候数出来的，不能 `len(rows)`。
    """
    err = _check_columns(columns)
    if err:
        return {"ok": False, "error": err}
    root = data_dir(script_dir)
    os.makedirs(root, exist_ok=True)
    path = os.path.join(root, safe_file(name))
    try:
        n = 0
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(columns)
        for row in rows:
            w.writerow(row)
            n += 1
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            f.write(buf.getvalue())
        buf.close()
    except OSError as e:
        return {"ok": False, "error": f"写不了：{e}"}
    return {"ok": True, "name": os.path.basename(path), "path": path,
            "rel": REL_PREFIX + os.path.basename(path),
            "columns": list(columns), "n_rows": n,
            "size": os.path.getsize(path) if os.path.isfile(path) else 0}


def import_file(script_dir: str, src_path: str, name: str = "",
                sheet: str = "") -> dict:
    """把用户给的 csv / Excel 收进来。

    **Excel 转成 csv 而不是直接引用**：JMeter 只认分隔符文件。转的时候顺带把
    表头与前几行报回界面，用户当场就能看出取到的是不是他要的那几列——客户给的
    xlsx 里合并单元格、标题行、多个 sheet 都是常事。
    """
    if not src_path or not os.path.isfile(src_path):
        return {"ok": False, "error": f"文件不在：{src_path}"}
    ext = os.path.splitext(src_path)[1].lower()
    target = name or os.path.splitext(os.path.basename(src_path))[0]

    if ext == ".csv":
        got = read_csv(src_path, limit=0)
        if not got.get("ok"):
            return got
        # csv 是原样拷进来的（不像 Excel 那样过 `write_csv` 重写一遍），所以列名
        # 那道闸要在这儿自己补上——不然客户给的 csv 就成了唯一一条绕过它的路
        cols = got.get("columns") or []
        if not cols:
            # Excel 分支有 `len(grid) < 2` 挡着，这边原先没有。0 字节的 csv、
            # 或者只有表头没有数据行的，收进来就是一份谁也匹配不上的数据文件，
            # 而 `recycle=true` 下 JMeter 每轮读到的是 `<EOF>`
            return {"ok": False, "error": "这个 csv 是空的：至少要有表头 + 一行数据"}
        err = _check_columns(cols, strict=True)
        if err:
            return {"ok": False, "error": err}
        root = data_dir(script_dir)
        os.makedirs(root, exist_ok=True)
        dest = os.path.join(root, safe_file(target))
        shutil.copy2(src_path, dest)
        head = read_csv(dest, limit=5)
        return {"ok": True, "name": os.path.basename(dest), "path": dest,
                "rel": REL_PREFIX + os.path.basename(dest),
                "columns": head.get("columns") or [],
                "n_rows": count_rows(dest), "preview": head.get("rows") or []}

    # xlsx / xls：走两端共用那份读表器（**不用 pandas**，见 sheet_reader 的说明）
    try:
        from pybase.sheets import load_sheets
        sheets = load_sheets(src_path)
    except Exception as e:                          # noqa: BLE001
        return {"ok": False, "error": f"读不了这个表：{e}"}
    if not sheets:
        return {"ok": False, "error": "这个表里一个 sheet 都没有"}
    # 指名了就用那个 sheet；没指名用第一个**有内容**的（客户的表里常有空白首页）
    picked = None
    for sname, rows in sheets:
        if sheet and sname != sheet:
            continue
        if any(any(str(c or "").strip() for c in row) for row in rows):
            picked = (sname, rows)
            break
    if picked is None:
        return {"ok": False, "error": f"没找到有内容的 sheet：{sheet or '(第一个)'}"}
    grid = [[str(c or "").strip() for c in row] for row in picked[1]]
    grid = [r for r in grid if any(r)]
    if len(grid) < 2:
        return {"ok": False, "error": "至少要有表头 + 一行数据"}
    res = write_csv(script_dir, target, grid[0], grid[1:])
    if res.get("ok"):
        res["preview"] = grid[1:6]
    return res


def generate(script_dir: str, name: str, columns: List[dict],
             rows: int = 100) -> dict:
    """「手打一份数据文件」：每列给一组值，轮着用。

        {"name": "kw", "values": ["北京", "上海"]}

    搜索关键词、地区这类"别老打同一个值"的参数用它。值用完就从头循环——行数
    由用户定，而他给的候选值往往只有几个。

    **只剩这一种生成方式**：原先还有「固定值」（整列同一个值）与「按序号」
    （`user{n}` + 起始 + 补零）两档，都已下线——整列一个值的话这一列压根不用
    进 csv（直接走用户定义变量），而按序号产出的串与参数取值方式里的「关联规则」
    一模一样，还多占一块磁盘、`recycle=true` 数到底还会绕回头从第一个重来。

    **上限一千万行**（`MAX_GENERATE_ROWS`）。实际用到的多半是几十万这个量级——
    一千万行是 230MB，跟着脚本拷进项目目录就是 230MB 的档案。

    要"每轮都得是个没用过的值"（新增用户这类接口）时，**别靠把行数堆大**：那种值
    更适合直接用 JMeter 函数（前缀 + 线程号 + 计数器），不占磁盘也不限量。生成
    对话框里有这句提示。
    """
    rows = max(1, min(int(rows or 1), MAX_GENERATE_ROWS))
    names = [str(c.get("name") or "").strip() for c in columns or []]
    if not names or not all(names):
        return {"ok": False, "error": "每一列都要有变量名"}

    cols = [[str(v) for v in (c.get("values") or [])] or [""] for c in columns]

    def _rows():
        for i in range(rows):
            yield [vals[i % len(vals)] for vals in cols]

    return write_csv(script_dir, name, names, _rows())


def delete(script_dir: str, name: str) -> dict:
    """删一份数据文件。**名字来自界面，要挡住 `../`**——这一步是删文件。"""
    root = data_dir(script_dir)
    path = os.path.join(root, os.path.basename(str(name or "")))
    if os.path.dirname(os.path.abspath(path)) != os.path.abspath(root):
        return {"ok": False, "error": "文件名不对"}
    if not os.path.isfile(path):
        return {"ok": False, "error": "这个文件已经不在了"}
    try:
        os.remove(path)
    except OSError as e:
        return {"ok": False, "error": f"删不掉：{e}"}
    return {"ok": True}


def datasets_for_jmx(script_dir: str, used_vars: Optional[List[str]] = None,
                     file_of: Optional[Dict[str, str]] = None) -> dict:
    """生成 jmx 时要装哪几个「CSV 数据文件设置」。

    **只装真的被用到的那些**（`used_vars` 是参数里标了"来自数据文件"的变量名）：
    脚本里挂一个没人引用的数据文件，压测时它照样每轮读一行，白白多一份磁盘 IO，
    而且看脚本的人会以为那些变量在哪儿被用着。

    **一个变量只能来自一份文件**（`file_of` 是参数上点名的文件）。多份文件都有
    `user`、`pwd` 这种同名列是常事（客户给一份、自己又生成一份），全挂上去的话
    JMeter 里后挂的会盖掉前面的——脚本照跑，用的却不是用户以为的那份账号，
    而界面上一点迹象都没有。所以：点了名就用点名的那份；没点名而只有一份文件
    含这一列就用它；有好几份又没点名，**挑第一份并把这件事报出来**。

    `variableNames` 给的是**文件的全部列、按表头顺序**——JMeter 按列序对应，
    只给用到的那几个会整体错位。
    """
    want = [v for v in (used_vars or []) if v]
    files = list_files(script_dir)
    by_name = {f["name"]: f for f in files}
    picked: Dict[str, dict] = {}
    warnings: List[str] = []
    missing: List[str] = []

    for var in want:
        named = (file_of or {}).get(var)
        f = by_name.get(named) if named else None
        if f is None:
            cands = [x for x in files if var in (x.get("columns") or [])]
            if not cands:
                missing.append(var)
                continue
            f = cands[0]
            if named:
                warnings.append(f"变量「{var}」指定的数据文件「{named}」不在了，"
                                f"改用「{f['name']}」")
            elif len(cands) > 1:
                warnings.append(f"变量「{var}」在 {len(cands)} 份数据文件里都有，"
                                f"用的是「{f['name']}」——要用别的就在参数那一行指定")
        picked[f["name"]] = f

    if missing:
        warnings.append("这几个变量标了「来自数据文件」，但没有哪份文件有这一列："
                        + "、".join(missing)
                        + "——本次按录制时的原值导出。数据文件的**列名必须与变量名"
                          "一模一样**才挂得上")
    out = [{"file": f["rel"], "variables": f.get("columns") or [],
            "name": f["name"], "n_rows": f["n_rows"]}
           for f in picked.values()]
    return {"datasets": out, "warnings": warnings, "missing": missing}
