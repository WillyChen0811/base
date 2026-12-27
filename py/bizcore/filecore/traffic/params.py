"""导出前的参数编辑：把录到的**写死的值**挑出来，让用户改成变量。

自动关联（`correlate.py`）管的是"服务器发给你、你又送回去"的动态值（token、
sessionId），那些不该让人手填。这里管的是**另一半**：录制时你自己敲进去的东西——
账号、密码、查询关键词、分页大小、日期区间。它们在 jmx 里是写死的字面量，换个
环境跑就得挨条改，而 JMeter GUI 里翻几十个采样器找一个用户名是最劝退的活。

做法是把它们提成**用户定义变量**（TestPlan 的 Arguments），请求里出现的地方
换成 `${名字}`。改一处，全脚本跟着变。

取值方式三种，**按"这个值从哪来"分**：

    固定值      整场压测一个值（关键词、分页大小）→ 用户定义变量
    数据文件    每轮取一行（账号密码这类**系统里必须真实存在**的值）→ CSV 数据文件设置
    唯一编号    每轮换一个没用过的（新增用户这类接口）→ 前缀 + 线程号 + 计数器，
                **不落盘、不限量**（见 `unique_expr`）

第三种是常见到必须有的：客户要压"添加用户"，用户名每次都得不一样，而拿 CSV 去
凑就要先造出几十万行、跑完还会绕回头撞名（`recycle=true`），而请求多半照样返回
200、只在业务上失败，压测报告里看不出来。

三条：

- **只出候选，不自动改**。哪个值是"要换环境的参数"、哪个只是碰巧的字符串，
  机器分不清。默认一个都不启用，由用户勾。
- **认领过的值不再出现**。自动关联已经接管的值（`correlate` 的产出）不进候选：
  两套机制同时改一个值，脚本里就会出现 `${token}` 被再替换成 `${参数1}` 这种。
- **同值同名合一条**。一个账号在十几个请求里出现，是一个参数不是十几个。
"""

from __future__ import annotations

import json
import re
from typing import Dict, List, Optional
from urllib.parse import parse_qsl, urlsplit

# 值短于这个不当参数：`1`、`ok` 这种到处都是，替换只会误伤
MIN_VALUE_LEN = 2
# 一条参数最多列这么多来源请求，界面上够用了
MAX_SAMPLES = 5

# 键名像这些的排在前面——它们几乎一定是"换个环境就要改"的东西。
# **只影响排序与提示，不影响收不收**：没在名单里的照样列出来，由用户判断。
_HINTS = {
    "账号": ("username", "user", "userName", "account", "loginname", "login_name",
             "mobile", "phone", "email", "uid"),
    "密码": ("password", "passwd", "pwd", "pass", "secret"),
    "验证码": ("captcha", "verifycode", "code", "smscode"),
    "查询条件": ("keyword", "key", "search", "query", "q", "name", "title", "condition"),
    "分页": ("page", "pageno", "pagenum", "pagesize", "size", "limit", "offset", "rows"),
    "时间": ("date", "time", "begintime", "endtime", "starttime", "start", "end"),
}

# 值本身长这样的不当参数：纯符号、纯空白
_JUNK = re.compile(r"^[\s\-_/.,:;=+*&|#@!?()\[\]{}<>\"']*$")


def scan(records: List[dict], taken: Optional[List[str]] = None) -> List[dict]:
    """扫出可以参数化的值。**只出候选**，默认一个都不启用。

    `taken` 是自动关联已经认领的值，一律排除。
    """
    used = {str(v) for v in (taken or []) if v}
    found: Dict[tuple, dict] = {}

    for rec in records or []:
        rid = rec.get("id")
        url = rec.get("url") or ""
        for key, value in _pairs_of(rec):
            if not _usable(key, value, used):
                continue
            item = found.setdefault((key, value), {
                "key": key,
                "value": value,
                "var_name": _var_name(key),
                "kind": _kind_of(key),
                "n": 0,
                "samples": [],
                "enabled": False,       # 默认不启用：机器分不清哪个值是真参数
            })
            item["n"] += 1
            if len(item["samples"]) < MAX_SAMPLES:
                item["samples"].append({"id": rid, "url": url})

    out = list(found.values())
    # 认得出语义的排前面，其次按出现次数（用得多的更像是全局参数）
    order = {name: i for i, name in enumerate(_HINTS)}
    out.sort(key=lambda x: (order.get(x["kind"], len(order)), -x["n"], x["key"]))
    _dedupe_var_names(out)
    return out


def apply(records: List[dict], params: List[dict]) -> List[dict]:
    """把启用的参数在请求里替换成 `${名字}`。

    **按值替换，不按键**：同一个账号可能在查询串里、也在 JSON 体里，键名还不一样
    （`username` / `loginName`），按键替换会漏掉一半。返回替换过的副本。
    """
    rules = [(p["value"], unique_expr(p) if p.get("from_unique")
              else "${%s}" % p["var_name"])
             for p in params or [] if p.get("enabled") and p.get("value")]
    if not rules:
        return records
    # 长的先替换：`admin123` 与 `admin` 同时是参数时，先替短的会把长的切碎
    rules.sort(key=lambda x: -len(x[0]))

    out = []
    for rec in records:
        item = dict(rec)
        for field in ("url", "post_data"):
            if item.get(field):
                text = str(item[field])
                for old, new in rules:
                    text = text.replace(old, new)
                item[field] = text
        if item.get("request_headers"):
            item["request_headers"] = {
                k: _replace_all(str(v), rules) for k, v in item["request_headers"].items()
            }
        out.append(item)
    return out


def variables_of(params: List[dict]) -> List[dict]:
    """启用的参数 → 用户定义变量。

    **标了「来自数据文件」的不进这里**：那些变量由 CSV 数据文件设置每轮赋值，
    再在「用户定义的变量」里放一个录制时的旧值，只会让人打开脚本时以为账号是
    写死的那一个（值本身不会生效——CSV 每轮都会盖掉它，但看的人不知道）。

    **「唯一编号」的也不进这里**，而且理由更硬：用户定义变量**只在启动时算一次**，
    把 `${__counter()}` 放进去，整场压测就是同一个号——脚本照跑，第二条数据起
    全部撞名。所以它是在请求里就地替换成表达式的（见 `unique_expr`）。
    """
    return [{"name": p["var_name"], "value": p["value"]}
            for p in params or []
            if p.get("enabled") and p.get("var_name")
            and not p.get("from_csv") and not p.get("from_unique")]


def unique_expr(p: dict) -> str:
    """「关联规则」这一档在请求里替换成什么。

    规则是**三段拼装，每段都可以不要**（用户口述："前缀（可选），线程号（可选+
    补零可选），序号（可选…）"）：

        前缀      unique_prefix，原样拼在最前面
        线程号    unique_thread；unique_thread_pad>0 时补零
        序号      unique_seq；unique_seq_mode 决定它多久加一次

    三段都不要就退化成空串（等于没参数化），调用方不会走到那一步——界面上至少
    得留一段。

    **线程号补零得绕一下**：`${__threadNum}` 返回的是裸整数，没有格式参数，所以
    要补零只能套 groovy（`ctx.getThreadNum()` 从 0 数，因此 +1）。不补零时直接用
    `${__threadNum}`，不为了统一都套 groovy——那是每条请求都要跑一遍的脚本。

    **序号两种模式，差别是"多久加一次"，别混**：

    - `iteration`（本轮迭代不变）→ `${xx_seq}`，值由**计数器配置元件**发（见
      `counters_of`）。配置元件一轮只走一次、把号存进变量，所以同一个值在这一轮
      的好几个请求上（新建、再查一遍、再改一下）拿到的是**同一个号**。
      **补零只有这条路做得到。**
    - `each`（每次取值自动加 1）→ 内联 `${__counter(TRUE/FALSE,)}` 函数，
      **每求值一次加一次**，同一轮里的几处会各拿一个号。`TRUE`=每线程各数各的、
      `FALSE`=全局共用一个。**这个函数没有格式参数，补不了零。**

    唯一性：带线程号时序号在**线程内**唯一（线程号已经把线程分开了）；不带线程号
    时序号是**全局**唯一（所有线程共用一个计数器）。所以"不带线程号就不唯一"是
    误解——两种都不撞。真正会重复的是**跨多次压测**（第二轮又从头数），由用户改
    一下前缀解决，不做时间戳（名字会长出一截，而改前缀是一秒钟的手工动作）。

    **不进用户定义变量**（见 variables_of）。

    前端 `ScriptDebugWorkflow.vue` 的 `uniqueExpr` 是这个函数的镜像，两边必须
    一模一样。
    """
    prefix = str(p.get("unique_prefix") or "")
    parts = [prefix] if prefix else []

    has_thread = bool(p.get("unique_thread"))
    if has_thread:
        pad = int(p.get("unique_thread_pad") or 0)
        if pad > 0:
            parts.append(
                "${__groovy(String.format('%%0%dd'\\, ctx.getThreadNum()+1))}" % pad)
        else:
            parts.append("${__threadNum}")

    if _wants_seq(p):
        # 分隔符只用在**线程号与序号之间**，不用在前缀后面：前缀是用户原样敲进去的
        # 串（要分隔自己在末尾敲一个），而 `user${__threadNum}${user_seq}` 里
        # 线程 1 序号 11 与线程 11 序号 1 会撞成同一个 `user111`
        if has_thread:
            parts.append(str(p.get("unique_sep", "_") or ""))
        if _seq_mode(p) == "each":
            # 每线程各数各的 / 全局共用一个——跟着"带不带线程号"走，与计数器元件
            # 的 per_user 同一条口径
            parts.append("${__counter(%s,)}"
                         % ("TRUE" if p.get("unique_thread") else "FALSE"))
        else:
            parts.append("${%s}" % seq_var(p))

    return "".join(parts)


def _wants_seq(p: dict) -> bool:
    """要不要序号那一段。

    **存量设置默认要**：`unique_seq` 这个键是后加的，之前所有「唯一编号」参数都
    带着序号。缺键当成 False 的话，用户上次存好的 `user1_1` 会悄悄变成 `user1`，
    而界面上一个字都不会提。
    """
    return bool(p.get("unique_seq", True))


def _seq_mode(p: dict) -> str:
    """序号多久加一次：`iteration`（本轮不变，默认）/ `each`（每次取值 +1）。"""
    return "each" if str(p.get("unique_seq_mode") or "") == "each" else "iteration"


def seq_var(p: dict) -> str:
    """序号那个变量叫什么。**跟着变量名走**，看脚本的人才对得上。"""
    return f"{p.get('var_name') or 'x'}_seq"


def counters_of(params: List[dict]) -> List[dict]:
    """启用的「关联规则」参数 → 要在 jmx 里挂哪几个计数器。

    **只有 `iteration` 那一档要挂计数器元件**：`each` 是内联 `${__counter()}`
    函数，自己就会发号，再挂一个同名计数器只会多出一个没人引用的配置元件。
    不要序号的（只有前缀 + 线程号）同理，一个都不挂。

    `per_user`：带线程号时**每个线程各数各的**（线程号已经把它们分开了）；
    不带线程号时**所有线程共用一个**——否则每个线程都从 1 数起，必撞。
    """
    out = []
    for p in params or []:
        if not (p.get("enabled") and p.get("var_name") and p.get("from_unique")):
            continue
        if not _wants_seq(p) or _seq_mode(p) != "iteration":
            continue
        pad = int(p.get("unique_pad") or 0)
        out.append({
            "name": seq_var(p),
            "start": int(p.get("unique_start") or 1),
            "format": "0" * pad if pad > 0 else "",
            "per_user": bool(p.get("unique_thread")),
        })
    return out


def csv_vars(params: List[dict]) -> List[str]:
    """哪些变量的值来自数据文件（决定 jmx 里挂哪几份 CSV）。"""
    return [p["var_name"] for p in params or []
            if p.get("enabled") and p.get("var_name") and p.get("from_csv")]


# ---------------------------------------------------------------- 内部

def _replace_all(text: str, rules) -> str:
    for old, new in rules:
        text = text.replace(old, new)
    return text


def _pairs_of(rec: dict) -> List[tuple]:
    """一条请求里的键值对：查询串 + 表单体 + JSON 体（含一层嵌套）。"""
    out: List[tuple] = []
    query = urlsplit(rec.get("url") or "").query
    if query:
        out.extend(parse_qsl(query, keep_blank_values=False))

    body = rec.get("post_data") or ""
    if not body:
        return out

    text = body.strip()
    if text.startswith("{") or text.startswith("["):
        try:
            out.extend(_json_pairs(json.loads(text)))
        except (ValueError, TypeError):
            pass
    elif "=" in text and "\n" not in text:
        out.extend(parse_qsl(text, keep_blank_values=False))
    return out


def _json_pairs(data, depth: int = 0) -> List[tuple]:
    """JSON 体里的标量键值对。**只下探两层**：再深就是业务数据结构了，
    把整棵树摊平会出来上百条候选，用户根本挑不动。"""
    out: List[tuple] = []
    if depth > 1:
        return out
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, (str, int, float)) and not isinstance(v, bool):
                out.append((str(k), str(v)))
            elif isinstance(v, (dict, list)):
                out.extend(_json_pairs(v, depth + 1))
    elif isinstance(data, list):
        for v in data[:5]:
            out.extend(_json_pairs(v, depth + 1))
    return out


def _usable(key: str, value: str, used: set) -> bool:
    if not key or value is None:
        return False
    value = str(value)
    if len(value) < MIN_VALUE_LEN or _JUNK.match(value):
        return False
    if value in used:
        return False                    # 自动关联已经接管了，别两套机制抢同一个值
    if value.startswith("${"):
        return False                    # 已经是变量
    return True


def _kind_of(key: str) -> str:
    low = re.sub(r"[^a-z0-9]", "", key.lower())
    for kind, names in _HINTS.items():
        if any(low == n or low.endswith(n) for n in names):
            return kind
    return ""


def _var_name(key: str) -> str:
    """变量名：只留字母数字下划线。JMeter 的 `${}` 里放中文能用，但脚本给别人
    看、在命令行上覆盖时都麻烦，所以中文键名退化成拼音以外的形式——直接用
    `p_1` 这种反而不知所云，于是保留能留的部分，全被过滤掉才编号。"""
    name = re.sub(r"[^0-9a-zA-Z_]", "_", key).strip("_")
    if not name or name[0].isdigit():
        name = f"p_{name}" if name else "param"
    return name


def _dedupe_var_names(items: List[dict]) -> None:
    """**变量名必须唯一**：两条参数同名的话，后一条的 `${名字}` 会取到前一条的值，
    而脚本照样能跑——错得无声无息。"""
    seen: Dict[str, int] = {}
    for it in items:
        base = it["var_name"]
        if base not in seen:
            seen[base] = 1
            continue
        seen[base] += 1
        it["var_name"] = f"{base}_{seen[base]}"
