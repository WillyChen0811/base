"""把一次压测的产物变成报告里那张性能附表要的内容。

从 321 份存档报告里数出来的（117 份有这张表、555 张实例），骨架是固定的：

    测试目标   ← 来自性能需求
    场景描述   ← 逐条操作流水
    执行情况   ← 数据表：事务名称 | 平均响应时间 | 事务失败率 | 吞吐量
    结果分析   ← 一句话结论 + HTML 报告截图

**数据只认 `statistics.json`，不自己统计 jtl。** 那个文件就是 HTML 报告上那张表的
数据源；自己再统计一遍，百分位算法、失败样本算不算、时间窗口怎么切都会有出入，
而用户手上同时有报告和文档，一对就露馅。

**列由模版决定，不由代码决定。** 用户在 Word 里把表做成几列、列叫什么名字，我们就
照着填——`COLUMN_SOURCES` 是"列名 → 怎么取值"的字典，认不出的列名留空等人工填
（CPU/内存这类 JMeter 根本抓不到的就是这样）。这样加一列不用改代码、不用维护几套
表格 XML，也不会有"生成 XML 格式出错"的风险。
"""

from __future__ import annotations

import json
import os
import re
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional

# 中文引号：报告里的写法是全角引号，且不会和 f-string 的双引号打架
Q, QQ = "\u201c", "\u201d"

# 报告里响应时间写成"16.763秒"，而 statistics.json 给的是毫秒
def _sec(ms) -> str:
    try:
        return f"{float(ms) / 1000:.3f}秒"
    except (TypeError, ValueError):
        return ""


def _pct(v) -> str:
    try:
        return f"{float(v):.2f}%".replace(".00%", "%")
    except (TypeError, ValueError):
        return ""


def _rate(v) -> str:
    try:
        return f"{float(v):.2f}/sec"
    except (TypeError, ValueError):
        return ""


def _int(v) -> str:
    try:
        return str(int(float(v)))
    except (TypeError, ValueError):
        return ""


# 列标题 → 从 statistics.json 的一行里怎么取。**别名都列上**：555 张表里同一个意思
# 有好几种写法（事务失败率/失败率、吞吐量/每秒事务数…），少写一个就会整列空着。
COLUMN_SOURCES = {
    "事务名称": lambda r, c: r.get("transaction", ""),
    "事务": lambda r, c: r.get("transaction", ""),
    "请求名称": lambda r, c: r.get("transaction", ""),
    "场景": lambda r, c: r.get("transaction", ""),
    "场景名称": lambda r, c: r.get("transaction", ""),
    "测试场景": lambda r, c: r.get("transaction", ""),

    # 存档里 12 张表把"平均响应时间"省写成"响应时间"/"时间（s）"，
    # 取的是同一个数——不认的话那一列整列空着
    "响应时间": lambda r, c: _sec(r.get("meanResTime")),
    "时间": lambda r, c: _sec(r.get("meanResTime")),

    "平均响应时间": lambda r, c: _sec(r.get("meanResTime")),
    "最大响应时间": lambda r, c: _sec(r.get("maxResTime")),
    "最小响应时间": lambda r, c: _sec(r.get("minResTime")),
    "中位响应时间": lambda r, c: _sec(r.get("medianResTime")),
    "90%响应时间": lambda r, c: _sec(r.get("pct1ResTime")),
    "95%响应时间": lambda r, c: _sec(r.get("pct2ResTime")),
    "99%响应时间": lambda r, c: _sec(r.get("pct3ResTime")),

    "事务失败率": lambda r, c: _pct(r.get("errorPct")),
    "请求失败率": lambda r, c: _pct(r.get("errorPct")),
    "失败率": lambda r, c: _pct(r.get("errorPct")),
    "错误率": lambda r, c: _pct(r.get("errorPct")),
    # 成功率 = 100 - 失败率。两种写法在存档里几乎对半（100:80），都得支持
    "事务成功率": lambda r, c: _pct(100 - float(r.get("errorPct") or 0)),
    "请求成功率": lambda r, c: _pct(100 - float(r.get("errorPct") or 0)),
    "成功率": lambda r, c: _pct(100 - float(r.get("errorPct") or 0)),

    # 吞吐量取 statistics.json 的 `throughput`，也就是 HTML 报告里那列
    # 「Transactions/s」。**叫 TPS 还是 QPS 取决于这一行是什么**：附表只列事务
    # （`rows_for(only=事务名)`），一行 = 一个事务控制器，那就是每秒事务数 TPS；
    # 脚本里没划事务控制器时取到的是请求行，同一个数就是每秒请求数 QPS。
    # 两个名字都认，值是同一个——JMeter 不会为这两种叫法算两个数
    "吞吐量": lambda r, c: _rate(r.get("throughput")),
    "每秒事务数": lambda r, c: _rate(r.get("throughput")),
    "每秒请求数": lambda r, c: _rate(r.get("throughput")),
    "每秒查询数": lambda r, c: _rate(r.get("throughput")),
    "TPS": lambda r, c: _rate(r.get("throughput")),
    "QPS": lambda r, c: _rate(r.get("throughput")),

    "事务数": lambda r, c: _int(r.get("sampleCount")),
    "样本数": lambda r, c: _int(r.get("sampleCount")),
    "请求数": lambda r, c: _int(r.get("sampleCount")),
    "失败数": lambda r, c: _int(r.get("errorCount")),
    # 成功数 = 总数 - 失败数。JMeter 不直接给，这一列得算
    "成功数": lambda r, c: _int((r.get("sampleCount") or 0) - (r.get("errorCount") or 0)),

    # 并发数不在 statistics.json 里（那是这次怎么跑的，不是跑出来的结果），
    # 由调用方从运行名/运行计划带进 context
    "并发用户数": lambda r, c: _int(c.get("vu")),
    "并发数": lambda r, c: _int(c.get("vu")),
    "用户数": lambda r, c: _int(c.get("vu")),
    "虚拟用户数": lambda r, c: _int(c.get("vu")),
    "序号": lambda r, c: "",     # 由填充引擎按行号写
}

# 界面上「报告里要哪几列」的候选。**一个意思只出一条**（别名仍然认，见上面），
# 摆十几个同义词只会让人挑花眼。顺序就是默认勾选时的顺序。
#
# 存档 552 张实测：`事务名称|平均响应时间|事务失败率|吞吐量` 100 张、
# 换成事务成功率的 80 张，这两套占了一多半，所以默认给前者那四列。
COLUMN_CHOICES = [
    {"name": "事务名称", "note": "脚本里事务控制器的名字", "default": True},
    {"name": "并发用户数", "note": "这次跑了多少并发（不是 JMeter 统计出来的）"},
    {"name": "样本数", "note": "Samples：这个事务跑了多少次"},
    {"name": "平均响应时间", "note": "Average，写成「1.234秒」", "default": True},
    {"name": "最大响应时间", "note": "Max"},
    {"name": "最小响应时间", "note": "Min"},
    {"name": "90%响应时间", "note": "90th pct"},
    {"name": "吞吐量", "note": "Transactions/s，写成「12.34/sec」", "default": True},
    {"name": "事务成功率", "note": "100 - 失败率"},
    {"name": "事务失败率", "note": "Error %", "default": True},
    {"name": "失败数", "note": "KO 的次数"},
    {"name": "CPU平均利用率", "note": "JMeter 抓不到，导出后人工填"},
    {"name": "内存平均利用率", "note": "JMeter 抓不到，导出后人工填"},
]

# 原型样表最宽 6 列（存档里就没有更宽的 JMeter 附表），再多就只能生成表格 XML，
# 那是最容易出「文档已损坏」的地方
MAX_COLUMNS = 6

# 认不出的列名就留空。JMeter 抓不到被测服务器的 CPU/内存，那要在服务器上装 agent，
# 留空让人工填，比整列不存在强——列不在的话，用户以为我们漏了。
UNKNOWN_HINT = ""


def real_cells(row):
    """一行里**真实存在**的格子。

    python-docx 会把跨 N 格的单元格重复展开成 N 个 Cell，所以 `row.cells` 读这张
    附表的表头会得到 `['事务名称','事务名称','平均响应时间','事务失败率','吞吐量']`
    ——"事务名称"占 2 格（gridSpan=2）。多出来那个不去掉，按表头匹配列时后面每一列
    都会往后错一位，整表填错。

    **按 `<w:tc>` 元素身份去重，不能按文本去重**：按文本的话，同一行里两个独立的
    空格子会被误并成一个。这条在委托单解析和质量特性表上都栽过，是同一个坑。
    """
    out, seen = [], []
    for c in row.cells:
        if any(c._tc is s for s in seen):
            continue
        seen.append(c._tc)
        out.append(c)
    return out


def normalize_header(text: str) -> str:
    """列标题去掉空白、括注、单位后再匹配。

    真实模版里写成「平均响应时间（s）」「事务失败率 」这种很常见，
    严格相等匹配会一个都对不上。
    """
    t = re.sub(r"[\s　]+", "", str(text or ""))
    t = re.sub(r"[（(\[【][^）)\]】]*[）)\]】]", "", t)
    return t.strip("：: ")


def load_statistics(report_dir: str) -> dict:
    """读 HTML 报告目录里的 statistics.json。"""
    path = os.path.join(report_dir or "", "statistics.json")
    if not os.path.isfile(path):
        return {"ok": False, "error": "报告里没有 statistics.json，可能这次跑失败了"}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        return {"ok": False, "error": f"读不了 statistics.json：{e}"}
    return {"ok": True, "data": data}


def run_summary(report_dir: str) -> dict:
    """一次运行的关键指标（statistics.json 的 Total 行）。

    给「挑哪一次运行做附表」用：光看运行名（日期_脚本_并发_序号）分不出哪次是
    有效的——跑挂了的那次也照样有名字。样本数、失败率、TPS 摆出来，一眼就知道
    该选哪条。**读不到不报错**，返回 `ok:False`：跑失败、报告被删都属正常，
    列表照样要出得来。
    """
    got = load_statistics(report_dir)
    if not got.get("ok"):
        return {"ok": False, "error": got.get("error", "")}
    total = got["data"].get("Total") or {}
    if not total:
        return {"ok": False, "error": "报告里没有 Total 汇总"}
    return {
        "ok": True,
        "samples": int(total.get("sampleCount") or 0),
        "errors": int(total.get("errorCount") or 0),
        "error_pct": round(float(total.get("errorPct") or 0), 2),
        "tps": round(float(total.get("throughput") or 0), 2),
        "avg_ms": round(float(total.get("meanResTime") or 0), 1),
        "pct90_ms": round(float(total.get("pct1ResTime") or 0), 1),
    }


def rows_for(report_dir: str, headers: List[str], context: Optional[dict] = None,
             include_total: bool = False, only: Optional[List[str]] = None) -> dict:
    """按模版表头，把 statistics.json 摊成表格行。

    **Total 行默认不要**：报告里那张表列的是各个事务，Total 是 JMeter 自己的汇总，
    混进去会让"事务名称"那列冒出一个叫 Total 的东西。要的话再打开。

    **`only` 给事务名清单时只留这些行**。statistics.json 里事务和它底下的每条
    请求是平级的（`登录` 与 `POST /api/login` 各一行，数还一模一样），全填进去
    等于同一个数在报告里写两遍。存档报告里那张表只列事务，所以调用方把 jmx 里的
    事务控制器名传进来筛。**筛不出东西时不筛**——脚本没用事务控制器时，
    按请求列总比出一张空表强。
    """
    got = load_statistics(report_dir)
    if not got.get("ok"):
        return got
    ctx = context or {}

    keys = [normalize_header(h) for h in headers]
    unknown = [h for h, k in zip(headers, keys) if k not in COLUMN_SOURCES]

    names = set(only or [])
    if names and not (names & set(got["data"].keys())):
        names = set()

    rows = []
    for name, stat in got["data"].items():
        if name == "Total" and not include_total:
            continue
        if names and name not in names:
            continue
        row = []
        for k in keys:
            fn = COLUMN_SOURCES.get(k)
            row.append(fn(stat, ctx) if fn else UNKNOWN_HINT)
        rows.append(row)

    if names:
        # 按脚本里事务的先后排，不按 statistics.json 的顺序——报告里那张表是照着
        # 业务流程读的（登录→查询→详情），字典序会把它打乱
        order = {n: i for i, n in enumerate(only or [])}
        rows.sort(key=lambda r: order.get(r[0], len(order)))
    else:
        # 事务在前、单个请求在后：报告里关心的是事务级的数
        rows.sort(key=lambda r: (r[0] or "").startswith(("GET ", "POST ", "PUT ", "DELETE ")))
    return {"ok": True, "rows": rows, "headers": list(headers),
            "unknown_columns": unknown, "n_rows": len(rows)}


# ---------------------------------------------------------------- 场景描述

_NS = {"": ""}


def _pairs(hash_tree):
    """JMeter 的 XML 是「元素 + 紧跟着它的 hashTree」成对排的，成对读出来。

    标准库的 ElementTree 没有 getparent，而这里必须知道父子关系——
    「这条请求在哪个事务控制器底下」正是要判的事。
    """
    kids = list(hash_tree)
    i = 0
    while i < len(kids):
        el = kids[i]
        sub = kids[i + 1] if i + 1 < len(kids) and kids[i + 1].tag == "hashTree" else None
        yield el, sub
        i += 2 if sub is not None else 1


def _bool_prop(el, name: str, default: bool = False) -> bool:
    for p in el.findall("boolProp"):
        if p.get("name") == name:
            return (p.text or "").strip().lower() == "true"
    return default


def stat_labels(root) -> List[str]:
    """这份脚本跑完之后，统计表里会出现哪些 Label（按脚本里的先后）。

    **这决定附表里一行是什么**，也就决定了吞吐量那一列是 TPS 还是 QPS：

    - 事务控制器勾了「生成父采样」(`TransactionController.parent=true`)——
      统计表里只有事务那一行，子请求不参与统计（结果树里仍看得到）。
      那一行的吞吐量 = 每秒完成多少次这个事务 = **TPS**。
    - 没勾——事务控制器自己不产生采样，统计表里是它底下**每条请求各一行**，
      那一行的吞吐量 = 每秒多少个请求 = **QPS**。

    所以"需求写的是某个接口的 QPS"这件事，在脚本这一层就定了，不是导出时换算。
    **绝不能拿 TPS × 请求数去凑 QPS**：那是"这个流程每秒发出多少个 HTTP 请求"，
    而且有条件跳转、有重试时请求数根本不是常数，错了也看不出来。
    """
    out: List[str] = []

    def walk(tree, inside_parent_tx: bool):
        for el, sub in _pairs(tree):
            if el.tag == "TransactionController":
                if _bool_prop(el, "TransactionController.parent", True):
                    out.append(el.get("testname", ""))
                    continue            # 子请求不进统计，不用再下钻
                if sub is not None:
                    walk(sub, False)
                continue
            if el.tag == "HTTPSamplerProxy" and not inside_parent_tx:
                out.append(el.get("testname", ""))
            if sub is not None:
                walk(sub, inside_parent_tx)

    # 根那层是个例外：`<jmeterTestPlan>` 底下直接就是一个 hashTree，
    # 没有"元素 + 紧跟的 hashTree"这种配对，按配对读会一个都读不到
    trees = [root] if root.tag == "hashTree" else root.findall("hashTree")
    for tree in trees:
        walk(tree, False)
    return [x for x in out if x]


def describe_script(jmx_path: str, vu: int = 0, duration_s: int = 0,
                    is_interface: bool = False, action: str = "",
                    use_request_name: bool = True) -> dict:
    """从 jmx 里读出"这个脚本干了什么"，拼成报告里那段场景描述。

    存档里真实的写法（JMeter 版 64 份，模式高度一致），首句现按用户口径写：

        打开JMeter，将登录请求放入事务控制器“登录”中；
        添加察看结果树、汇总报告和HTTP信息头管理器；
        设置线程数为50，持续180秒，记录执行结果。

    **每一句都有对应的数据**，所以能生成。不猜的部分一律不写——宁可少一句，
    也不要写一句用户没做过的操作，那是要进检测报告的。
    """
    info = {"transactions": [], "samplers": [], "timers": [],
            "configured_components": [], "csv_vars": [],
            "extractors": [], "has_header_manager": False, "has_cookie_manager": False,
            "stat_labels": []}
    try:
        tree = ET.parse(jmx_path)
    except (OSError, ET.ParseError) as e:
        return {"ok": False, "error": f"读不了脚本：{e}", **info}

    root = tree.getroot()
    info["stat_labels"] = stat_labels(root)

    def remember_component(label: str) -> None:
        """按 JMX 出现顺序记配置项；同类多次只在描述里说一次。"""
        if label and label not in info["configured_components"]:
            info["configured_components"].append(label)

    for el in root.iter():
        tag = el.tag
        name = el.get("testname", "")
        enabled = el.get("enabled", "true").lower() != "false"
        if tag == "TransactionController":
            info["transactions"].append(name)
        elif tag == "HTTPSamplerProxy" and enabled:
            if name and name not in info["samplers"]:
                info["samplers"].append(name)
        elif tag == "ResponseAssertion" and enabled:
            # 只记"这脚本挂了响应断言"，**不收断言文本**。原先按
            # `prop 名以 - 开头` 去捞 `Asserion.test_strings`（JMeter 自己就把
            # assertion 拼错成这样，别顺手改）里的值——那里面每条的 prop 名是
            # **值的 hashCode**，只有哈希是负数的才以 `-` 开头，正数哈希的断言
            # 一条都取不到。而场景描述从头到尾只用得着"有没有挂"这一件事
            # （`configured_components`），捞出来的文本一个消费者都没有。
            remember_component("响应断言")
        elif tag == "ConstantTimer" and enabled:
            delay = next((s.text or "" for s in el.findall("stringProp")
                          if s.get("name") == "ConstantTimer.delay"), "").strip()
            if delay:
                info["timers"].append(delay)
        elif tag == "CSVDataSet":
            for s in el.iter("stringProp"):
                if s.get("name") == "variableNames" and s.text:
                    info["csv_vars"] += [v.strip() for v in s.text.split(",") if v.strip()]
        elif tag in ("RegexExtractor", "JSONPostProcessor", "BoundaryExtractor"):
            info["extractors"].append(name)
        elif tag == "HeaderManager" and enabled:
            info["has_header_manager"] = True
            remember_component("HTTP信息头管理器")
        elif tag == "CookieManager" and enabled:
            info["has_cookie_manager"] = True
            remember_component("HTTP Cookie管理器")
        elif tag == "ResultCollector" and enabled:
            remember_component(name or "结果监听器")

    # 首句按"这脚本是怎么编出来的"分三档，都以事务/请求的名字收尾：
    #
    #   有事务   打开JMeter，将{事务名}[接口]请求放入事务控制器“{事务名}”中；
    #            （多个事务就一个个列出来重复写，逗号连，末尾一个分号）
    #   有请求   使用JMeter编制脚本，添加线程组，将{表名}[接口]请求写入“{请求名}”请求；
    #   都没有   使用JMeter录制脚本；
    #
    # 没划过事务的脚本（接口发包转过来的多半如此）事务那一句根本没得写，所以
    # 第二档改用「表名」（挂靠需求的名字，action）+ 采样器原名。请求名默认照
    # 脚本里的原名写（`actionx` 这种代码名不见得适合进报告，所以给了关掉的
    # 口子：关掉就笼统写成「HTTP请求」）。
    word = "接口请求" if is_interface else "请求"
    if info["transactions"]:
        clauses = [f"将{t}{word}放入事务控制器{Q}{t}{QQ}中"
                   for t in info["transactions"]]
        lines = [f"打开JMeter，{'，'.join(clauses)}；"]
    elif action:
        if use_request_name and info["samplers"]:
            reqs = "、".join(f"{Q}{n}{QQ}" for n in info["samplers"])
        else:
            reqs = "HTTP"
        lines = [f"使用JMeter编制脚本，添加线程组，"
                 f"将{action}{word}写入{reqs}请求；"]
    else:
        lines = ["使用JMeter录制脚本；"]
    if info["csv_vars"]:
        names = "、".join(info["csv_vars"])
        lines.append(f"配置CSV数据文件，变量名称为{Q}{names}{QQ}；")
    if info["extractors"]:
        lines.append(f"添加提取器{'、'.join(info['extractors'])}，用于关联动态值；")
    if info["configured_components"]:
        lines.append(f"添加{'、'.join(info['configured_components'])}；")

    if info["timers"]:
        delays = []
        for raw in info["timers"]:
            try:
                seconds = float(raw) / 1000
                value = f"{seconds:g}秒"
            except ValueError:
                value = f"{raw}毫秒"
            if value not in delays:
                delays.append(value)
        if len(delays) == 1:
            lines.append(f"添加固定定时器设置线程延迟时间为{delays[0]}；")
        else:
            lines.append(f"添加固定定时器，线程延迟时间分别为{'、'.join(delays)}；")

    tail = []
    if vu:
        tail.append(f"设置线程数为{vu}")
    if duration_s:
        tail.append(f"持续时间为{duration_s}秒")
    tail.append("运行脚本，记录执行结果。")
    lines.append("，".join(tail))

    return {"ok": True, "text": "\n".join(lines), **info}


# ---------------------------------------------------------------- 结果分析

def conclude(report_dir: str, vu: int, action: str = "",
             figure_label: str = "", verdict: str = "满足测试目标",
             rate_kind: str = "success") -> dict:
    """拼报告里那句结论——**只在需求还没写 test_result 时才走到这里**。

    分工写死在 `appendix.build_item` / `link._manual_item`：需求的 `test_result`
    有值时，附表结论由 `shared.conclusions.appendix_conclusion` 从它简写而来
    （三处同源，见 shared/conclusions 模块 docstring）；本函数是**新报告的回退
    路径**——需求表末列还空着、只有一次压测跑出来的 statistics.json，那就照压测
    数据现算一句。所以它不是死代码，但也**不该拿它去覆盖已有的 test_result**：
    重新组一遍必然与需求表末列、第一章那两处对不上，而三处同在一份报告里。

    存档里的真实写法：

        系统100用户并发队伍管理-查询操作平均响应时间为0.292秒；满足测试目标。图1-1 HTML报告图

    **结论词按套路直接下**（用户定的）：挂到报告里生成的本来就都是通过的，
    不通过的不会走到这一步；真有少数不通过，手工改一句比每次都留空要省事得多。
    `verdict` 传空串就不写结论词。
    """
    got = load_statistics(report_dir)
    if not got.get("ok"):
        return got
    data = got["data"]
    total = data.get("Total") or {}
    if not total:
        # 没有 Total 就取第一行，总比不给强
        total = next(iter(data.values()), {})

    mean = _sec(total.get("meanResTime"))
    error_pct = float(total.get("errorPct") or 0)
    # 自动结论默认写成功率；只有附表明确选择了失败率列才写失败率。
    # 两列都没选时仍写成功率，与用户看到的列选择规则一致。
    is_failure = rate_kind == "failure"
    rate = _pct(error_pct if is_failure else 100 - error_pct)
    # "系统100用户并发进行队伍管理-查询"——**"并发"后面要有"进行"**，
    # 少一个字就成了"并发队伍管理-查询"，读起来像是在并发一个名词
    parts = [f"系统{vu}用户并发进行{action}".rstrip()] if vu else [action]
    if mean:
        parts.append(f"平均响应时间为{mean}")
    if rate:
        parts.append(f"事务{'失败' if is_failure else '成功'}率为{rate}")
    text = "，".join([p for p in parts if p]) + "；"
    if verdict:
        text += verdict + "。"
    if figure_label:
        text += figure_label

    return {"ok": True, "text": text, "mean": mean,
            "error_pct": _pct(error_pct), "rate": rate,
            "rate_kind": "failure" if is_failure else "success",
            "verdict": verdict}


# ---------------------------------------------------------------- 编号

def perf_section_no(has_user_docs: bool, has_functional: bool = True) -> str:
    """性能效率那一节的章节号。**表号前缀就是它**（表4.1.2-1 里的 4.1.2）。

    从 321 份存档里数出来的分布，规则就是"数到第几节"：

        4.1 软件质量 / 4.1.1 功能性 / 4.1.2 性能效率        → 表4.1.2-N（210 次）
        4.1 用户文档集 / 4.2 软件质量 / 4.2.1 功能性 /
                                       4.2.2 性能效率        → 表4.2.2-N（164 次）

    只有性能、连功能性都没有时才是 4.1.1（16 次，少见）——所以**不能默认 4.1.1**。
    """
    major = 2 if has_user_docs else 1
    minor = 2 if has_functional else 1
    return f"4.{major}.{minor}"


def tech_section_no(has_user_docs: bool) -> str:
    """技术指标那一节的章节号（表4.1.1.1-1 里的 4.1.1.1）。

    技术指标永远是功能性的下一级——与 `plan_section_numbers`、缺陷记录同一条
    口径，所以它是 `功能性节号 + .1`，不单独占一节。
    """
    return f"4.{2 if has_user_docs else 1}.1.1"


def numbering(section_no: str, table_index: int, n_figures: int = 1,
              figure_index: int = 0) -> dict:
    """一张附表的表号与图号。

    实测口径（4 份报告逐张核对）：**图号第一段是"第几张附表"，第二段是表内第几张图**，
    第 1 张表的图是 1-1、1-2、1-3，第 2 张表从 2-1 开始。

    **表号按节各编各的，图号全局连续**：表号带着节号前缀（技术指标 表4.1.1.1-N、
    性能 表4.1.2-N），两节各从 1 开始不会混；图号只有"图N-M"没有节号前缀，
    两节都从 1 开始的话，文档里就会有两个"图1-1"。所以 `figure_index` 由调用方
    按全局次序给（技术指标先数，性能接着往下），不给就跟表号走。
    """
    fig = figure_index or table_index
    return {
        "table_label": f"表{section_no}-{table_index}",
        "figure_labels": [f"图{fig}-{i}" for i in range(1, max(1, n_figures) + 1)],
    }
