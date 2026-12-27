"""生成 JMeter 5.x 测试脚本（.jmx）。

产出结构与手工搭出来的一样，导进 JMeter 打开即可跑：

    TestPlan
    └ ThreadGroup（线程数/循环次数界面可填）
      ├ HTTP Cookie 管理器          ← 会话保持交给它，脚本里不碰 Cookie 头
      ├ 事务控制器「登录」
      │ └ HTTP 请求 POST /api/login  ← 协议/域名/端口/路径都写在这条上
      │   ├ HTTP 信息头管理器        ← **这条请求发出去的完整请求头**
      │   └ JSON 提取器 token       ← 自动关联挂在产出它的那条下面
      ├ 事务控制器「查询」
      │ └ …
      └ 察看结果树

**照 JMeter 自己录出来的样子**：每条请求是自足的——协议、域名、端口、路径、
完整请求头全写在它自己身上。曾经把公共头提到「全局信息头管理器」、把域名端口
提到「HTTP请求默认值」，各条只留差异；脚本是短了，但打开一条请求看不到它真正
发出去的是什么，跟录制记录逐字对不上，改一条还得记着上面还有一层。用 JMeter
录过的人也不会这么摆。**这里只做参数化改造**（把值换成 `${变量}`），其余照录。

**jmx 是纯文本 XML，但不能用字符串拼接凑合**——JMeter 对元素名、属性名、
`hashTree` 的配对极其敏感，少一个 hashTree 打开就是空的测试计划，而且不报错。
所以这里每个元素都由 `_node()` 统一产出，配对由它保证，调用方管不着。
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from .correlate import (consumers_of, extract_value, find_correlations,
                        replacement_map)

# 导出时默认剔除的资源类型：压测脚本不需要图片字体，留着只会淹没真正的接口
DEFAULT_EXCLUDE_TYPES = ("Image", "Font", "Media", "Stylesheet", "Other", "Ping")

# 这些请求头不进脚本：JMeter 自己会算，硬写反而出错
_DROP_HEADERS = {
    "cookie",           # 交给 Cookie 管理器，写死会锁在录制时那个会话上
    "content-length",   # 请求体一改就对不上，JMeter 自己算
    "host",             # 由域名推导
    "connection", "keep-alive", "upgrade-insecure-requests",
    "sec-fetch-mode", "sec-fetch-site", "sec-fetch-dest", "sec-fetch-user",
    "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform",
    "accept-encoding",  # 让 JMeter 按自身能力协商，否则可能拿到解不开的 br
}

# XML 1.0 不允许的控制字符（录到的二进制片段里会有）
_BAD_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _esc(text: Any) -> str:
    if text is None:
        return ""
    s = str(text)
    s = _BAD_XML.sub("", s)
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


class _Builder:
    """按缩进层级攒 XML，并保证每个元素后面都跟一个 hashTree。"""

    def __init__(self):
        self.lines: List[str] = []

    def raw(self, indent: int, text: str) -> None:
        self.lines.append("  " * indent + text)

    def node(self, indent: int, tag: str, attrs: Dict[str, str],
             body: Optional[List[str]] = None,
             children: Optional[List[Tuple]] = None) -> None:
        """写一个元素 + 它的 hashTree。

        body     元素自身的属性行（stringProp/boolProp…）
        children 子元素，进 hashTree；每项是 (tag, attrs, body, children)
        """
        attr_s = " ".join(f'{k}="{_esc(v)}"' for k, v in attrs.items())
        if body:
            self.raw(indent, f"<{tag} {attr_s}>")
            for line in body:
                self.raw(indent + 1, line)
            self.raw(indent, f"</{tag}>")
        else:
            self.raw(indent, f"<{tag} {attr_s}/>")

        if children:
            self.raw(indent, "<hashTree>")
            for child in children:
                tag2, attrs2, body2, children2 = (list(child) + [None, None])[:4]
                self.node(indent + 1, tag2, attrs2, body2, children2)
            self.raw(indent, "</hashTree>")
        else:
            self.raw(indent, "<hashTree/>")

    def text(self) -> str:
        return "\n".join(self.lines)


def _gui(tag: str, gui: str, testclass: str, name: str) -> Dict[str, str]:
    return {
        "guiclass": gui,
        "testclass": testclass,
        "testname": name,
        "enabled": "true",
    }


# ------------------------------------------------------------------ 各元素

def _test_plan_body(comment: str, variables: Optional[List[dict]] = None) -> List[str]:
    """测试计划。`variables` 落进「用户定义的变量」，请求里对应的值已换成 `${名字}`。

    换环境要改的东西（账号、关键词、分页）**集中在这一处**，不用去几十个采样器
    里逐条找——那是 JMeter GUI 里最劝退的活。
    """
    args = []
    for v in variables or []:
        args += [
            f'    <elementProp name="{_esc(v["name"])}" elementType="Argument">',
            f'      <stringProp name="Argument.name">{_esc(v["name"])}</stringProp>',
            f'      <stringProp name="Argument.value">{_esc(v["value"])}</stringProp>',
            '      <stringProp name="Argument.metadata">=</stringProp>',
            "    </elementProp>",
        ]
    udv = (['  <collectionProp name="Arguments.arguments">'] + args
           + ["  </collectionProp>"]) if args else \
          ['  <collectionProp name="Arguments.arguments"/>']

    return [
        f"<stringProp name=\"TestPlan.comments\">{_esc(comment)}</stringProp>",
        '<boolProp name="TestPlan.functional_mode">false</boolProp>',
        '<boolProp name="TestPlan.tearDown_on_shutdown">true</boolProp>',
        '<boolProp name="TestPlan.serialize_threadgroups">false</boolProp>',
        '<elementProp name="TestPlan.user_defined_variables" elementType="Arguments"'
        ' guiclass="ArgumentsPanel" testclass="Arguments" testname="用户定义的变量" enabled="true">',
        *udv,
        "</elementProp>",
        '<stringProp name="TestPlan.user_define_classpath"></stringProp>',
    ]


def _thread_group_body(threads: int, ramp: int, loops: int) -> List[str]:
    """线程组。**并发/循环/ramp 写死数字,不写属性函数。**

    曾经写成 `${__P(名字,默认值)}`,靠运行时 `-Jusers=300` 传值。那条路撤了:
    它是"跑起来才知道对不对",而且**用 JMeter GUI 保存一次就没了**(它按自己的
    schema 写回,stringProp 的 scheduler 变回 boolProp、调度器没勾还会把
    duration 整个删掉),于是又要有个「修好这个脚本」的按钮去改回来,修完还对不上
    就只能干瞪眼。现在跑之前由 `perf/parameterize.apply` 把这次要用的数直接写进
    文件——**打开 jmx 一眼就能核对这次跑多少并发、多少秒**,跟 JMeter 自己写的
    脚本长得一模一样。这里写的是导出时的初值。
    """
    return [
        '<stringProp name="ThreadGroup.on_sample_error">continue</stringProp>',
        '<elementProp name="ThreadGroup.main_controller" elementType="LoopController"'
        ' guiclass="LoopControlPanel" testclass="LoopController" testname="循环控制器" enabled="true">',
        f'  <boolProp name="LoopController.continue_forever">{str(int(loops) < 0).lower()}</boolProp>',
        f'  <stringProp name="LoopController.loops">{int(loops)}</stringProp>',
        "</elementProp>",
        f'<stringProp name="ThreadGroup.num_threads">{int(threads)}</stringProp>',
        f'<stringProp name="ThreadGroup.ramp_time">{int(ramp)}</stringProp>',
        # scheduler 用 boolProp:**这是 JMeter 自己的写法**,它保存时不会改动。
        # 导出时一律 false + duration 0(跑一遍),真要跑多久由运行页写进来
        '<boolProp name="ThreadGroup.scheduler">false</boolProp>',
        '<stringProp name="ThreadGroup.duration">0</stringProp>',
        '<stringProp name="ThreadGroup.delay"></stringProp>',
        '<boolProp name="ThreadGroup.same_user_on_next_iteration">true</boolProp>',
    ]


def _cookie_manager() -> Tuple:
    return (
        "CookieManager",
        _gui("CookieManager", "CookiePanel", "CookieManager", "HTTP Cookie管理器"),
        [
            '<collectionProp name="CookieManager.cookies"/>',
            '<boolProp name="CookieManager.clearEachIteration">true</boolProp>',
            '<boolProp name="CookieManager.controlledByThreadGroup">false</boolProp>',
        ],
        None,
    )


def _csv_data_set(file: str, variables: List[str], name: str = "") -> Tuple:
    """CSV 数据文件设置：账号、密码这类"每轮换一个"的值从文件里读。

    几条定死的：

    - **路径写相对的**（`./data/xxx.csv`）。JMeter 解析相对路径以 jmx 文件所在
      目录为基准，所以整个脚本目录拷到别处（传档、拷到 Windows 压测机）照样跑。
      写绝对路径换台机器就是 "File not found"，看不出是路径问题。
    - **`recycle=true`**（读完从头再来）+ **`stopThread=false`**：压测跑的轮数
      多半比数据行数多，不循环的话后面的线程全拿到 `<EOF>` 当账号。
    - **`ignoreFirstLine=true`**：第一行是列名，它同时就是变量名，
      不让用户在两处各写一遍——写岔了的症状是变量取到隔壁那一列的值。
    - **`shareMode=shareMode.all`**：所有线程共用一份指针，一个线程取一行，
      账号才不会撞。按线程各读一份的话，每个线程都从第一行开始。
    """
    return (
        "CSVDataSet",
        _gui("CSVDataSet", "TestBeanGUI", "CSVDataSet", name or f"CSV数据文件设置 {file}"),
        [
            f'<stringProp name="filename">{_esc(file)}</stringProp>',
            '<stringProp name="fileEncoding">UTF-8</stringProp>',
            f'<stringProp name="variableNames">{_esc(",".join(variables))}</stringProp>',
            '<boolProp name="ignoreFirstLine">true</boolProp>',
            '<stringProp name="delimiter">,</stringProp>',
            '<boolProp name="quotedData">true</boolProp>',
            '<boolProp name="recycle">true</boolProp>',
            '<boolProp name="stopThread">false</boolProp>',
            '<stringProp name="shareMode">shareMode.all</stringProp>',
        ],
        None,
    )


def _counter_config(name: str, start: int = 1, fmt: str = "",
                    per_user: bool = True) -> Tuple:
    """计数器：给「唯一编号」那一档发号（`user${__threadNum}_${user_seq}` 里的序号）。

    **用配置元件而不是内联 `${__counter()}` 函数**：函数是每求值一次加一次，而
    同一个值在一轮里常常出现在好几个请求上（新建、再查一遍、再改一下），内联的话
    这几处会拿到不同的号，业务上直接串了。配置元件一轮只走一次、把号存进变量，
    之后到处引用的都是同一个。补零（`format`）也只有它做得了。

    `per_user=true` 每个线程各数各的（配合 `${__threadNum}` 才不撞）；
    `false` 是所有线程共用一个（不带线程号时必须这样，否则每个线程都从 1 数起）。
    """
    return (
        "CounterConfig",
        _gui("CounterConfig", "CounterConfigGui", "CounterConfig", f"计数器 {name}"),
        [
            f'<stringProp name="CounterConfig.start">{int(start)}</stringProp>',
            '<stringProp name="CounterConfig.end"></stringProp>',
            '<stringProp name="CounterConfig.incr">1</stringProp>',
            f'<stringProp name="CounterConfig.name">{_esc(name)}</stringProp>',
            f'<stringProp name="CounterConfig.format">{_esc(fmt)}</stringProp>',
            f'<boolProp name="CounterConfig.per_user">{str(bool(per_user)).lower()}</boolProp>',
        ],
        None,
    )


def _header_manager(headers: List[Tuple[str, str]], name: str) -> Tuple:
    body = ['<collectionProp name="HeaderManager.headers">']
    for k, v in headers:
        body += [
            '  <elementProp name="" elementType="Header">',
            f'    <stringProp name="Header.name">{_esc(k)}</stringProp>',
            f'    <stringProp name="Header.value">{_esc(v)}</stringProp>',
            "  </elementProp>",
        ]
    body.append("</collectionProp>")
    return ("HeaderManager", _gui("HeaderManager", "HeaderPanel", "HeaderManager", name), body, None)


def _once_only(children: List[Tuple]) -> Tuple:
    """仅一次控制器：里面的东西**每个线程只跑第一轮**。

    登录就是这样：压测循环里每转一圈重登一次，压的是登录接口而不是被测的业务，
    而且不少系统会因为重复登录把上一次的会话踢掉。放进这里，登录只在每个线程
    开头做一次，后面的循环直接用已有会话。
    """
    return (
        "OnceOnlyController",
        _gui("OnceOnlyController", "OnceOnlyControllerGui", "OnceOnlyController", "仅一次"),
        [],
        children,
    )


def _transaction_controller(name: str, children: List[Tuple],
                            parent: bool = True) -> Tuple:
    """事务控制器。

    `parent`（JMeter 里那个「Generate parent sample」）**决定统计表里这一段是
    一行还是几行**，也就决定了报告附表里吞吐量那列是 TPS 还是 QPS：

        parent=True   统计表里只有事务这一行，子请求不参与统计
                      → 每秒完成多少次这个事务 = TPS（默认，业务级压测要的）
        parent=False  事务控制器自己不产生采样，底下每条请求各一行
                      → 每秒多少个请求 = QPS（需求写着某接口 QPS 时用这个）

    **不做换算**：TPS × 请求数 ≠ 那个接口的 QPS（有条件跳转、有重试时请求数
    根本不是常数），要接口级的数就得让那条请求自己成为一个统计行。
    """
    return (
        "TransactionController",
        _gui("TransactionController", "TransactionControllerGui", "TransactionController", name),
        [
            '<boolProp name="TransactionController.includeTimers">false</boolProp>',
            f'<boolProp name="TransactionController.parent">{str(bool(parent)).lower()}</boolProp>',
        ],
        children or [("TestAction", _gui("TestAction", "TestActionGui", "TestAction", "空事务占位"),
                      ['<intProp name="ActionProcessor.action">1</intProp>',
                       '<intProp name="ActionProcessor.target">0</intProp>',
                       '<stringProp name="ActionProcessor.duration">0</stringProp>'], None)],
    )


def _result_collector() -> Tuple:
    save = [
        "<objProp>",
        "  <name>saveConfig</name>",
        '  <value class="SampleSaveConfiguration">',
        "    <time>true</time><latency>true</latency><timestamp>true</timestamp>",
        "    <success>true</success><label>true</label><code>true</code>",
        "    <message>true</message><threadName>true</threadName><dataType>true</dataType>",
        "    <encoding>false</encoding><assertions>true</assertions><subresults>true</subresults>",
        "    <responseData>false</responseData><samplerData>false</samplerData><xml>false</xml>",
        "    <fieldNames>true</fieldNames><responseHeaders>false</responseHeaders>",
        "    <requestHeaders>false</requestHeaders><responseDataOnError>false</responseDataOnError>",
        "    <saveAssertionResultsFailureMessage>true</saveAssertionResultsFailureMessage>",
        "    <assertionsResultsToSave>0</assertionsResultsToSave><bytes>true</bytes>",
        "    <sentBytes>true</sentBytes><url>true</url><threadCounts>true</threadCounts>",
        "    <idleTime>true</idleTime><connectTime>true</connectTime>",
        "  </value>",
        "</objProp>",
    ]
    return (
        "ResultCollector",
        _gui("ResultCollector", "ViewResultsFullVisualizer", "ResultCollector", "察看结果树"),
        ['<boolProp name="ResultCollector.error_logging">false</boolProp>', *save,
         '<stringProp name="filename"></stringProp>'],
        None,
    )


def _json_extractor(var: str, expr: str) -> Tuple:
    return (
        "JSONPostProcessor",
        _gui("JSONPostProcessor", "JSONPostProcessorGui", "JSONPostProcessor", f"提取 {var}"),
        [
            f'<stringProp name="JSONPostProcessor.referenceNames">{_esc(var)}</stringProp>',
            f'<stringProp name="JSONPostProcessor.jsonPathExprs">{_esc(expr)}</stringProp>',
            '<stringProp name="JSONPostProcessor.match_numbers">1</stringProp>',
            f'<stringProp name="JSONPostProcessor.defaultValues">{_esc(var)}_NOT_FOUND</stringProp>',
        ],
        None,
    )


def _regex_extractor(var: str, regex: str, use_headers: bool = False) -> Tuple:
    return (
        "RegexExtractor",
        _gui("RegexExtractor", "RegexExtractorGui", "RegexExtractor", f"提取 {var}"),
        [
            f'<stringProp name="RegexExtractor.useHeaders">{"true" if use_headers else "false"}</stringProp>',
            f'<stringProp name="RegexExtractor.refname">{_esc(var)}</stringProp>',
            f'<stringProp name="RegexExtractor.regex">{_esc(regex)}</stringProp>',
            '<stringProp name="RegexExtractor.template">$1$</stringProp>',
            '<stringProp name="RegexExtractor.default">' + _esc(var) + '_NOT_FOUND</stringProp>',
            '<stringProp name="RegexExtractor.match_number">1</stringProp>',
        ],
        None,
    )


def _sampler(rec: dict, headers: List[Tuple[str, str]],
             children: List[Tuple]) -> Tuple:
    """一条 HTTP 请求。**自足**：协议、域名、端口、路径都写在它自己身上。

    与 JMeter 录制器出来的一样，不靠「HTTP请求默认值」兜底——那样打开一条请求
    看不出它到底发去哪，而同一次录制里 http 页面 + https 接口、多个域名都是常事。

    查询串**留在 path 里不拆成参数**：拆了要处理编码、重复键、数组写法，
    出错概率远大于收益，而 JMeter 对带 query 的 path 支持得很好。
    """
    parts = urlsplit(rec.get("url") or "")
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    body_data = rec.get("post_data") or ""
    ctype = ""
    for k, v in (rec.get("request_headers") or {}).items():
        if k.lower() == "content-type":
            ctype = str(v).lower()

    props: List[str] = []
    if body_data and "application/x-www-form-urlencoded" in ctype:
        # 表单 POST 拆成参数，JMeter 里可读可改；raw 模式下是一坨串
        props.append('<elementProp name="HTTPsampler.Arguments" elementType="Arguments"'
                     ' guiclass="HTTPArgumentsPanel" testclass="Arguments"'
                     ' testname="用户定义的变量" enabled="true">')
        props.append('  <collectionProp name="Arguments.arguments">')
        for pair in body_data.split("&"):
            if not pair:
                continue
            name, _, val = pair.partition("=")
            props += [
                f'    <elementProp name="{_esc(name)}" elementType="HTTPArgument">',
                '      <boolProp name="HTTPArgument.always_encode">true</boolProp>',
                f'      <stringProp name="Argument.value">{_esc(val)}</stringProp>',
                '      <stringProp name="Argument.metadata">=</stringProp>',
                '      <boolProp name="HTTPArgument.use_equals">true</boolProp>',
                f'      <stringProp name="Argument.name">{_esc(name)}</stringProp>',
                "    </elementProp>",
            ]
        props += ["  </collectionProp>", "</elementProp>"]
        raw_body = False
    elif body_data:
        props += [
            '<boolProp name="HTTPSampler.postBodyRaw">true</boolProp>',
            '<elementProp name="HTTPsampler.Arguments" elementType="Arguments">',
            '  <collectionProp name="Arguments.arguments">',
            '    <elementProp name="" elementType="HTTPArgument">',
            '      <boolProp name="HTTPArgument.always_encode">false</boolProp>',
            f'      <stringProp name="Argument.value">{_esc(body_data)}</stringProp>',
            '      <stringProp name="Argument.metadata">=</stringProp>',
            "    </elementProp>",
            "  </collectionProp>",
            "</elementProp>",
        ]
        raw_body = True
    else:
        props += [
            '<elementProp name="HTTPsampler.Arguments" elementType="Arguments"'
            ' guiclass="HTTPArgumentsPanel" testclass="Arguments"'
            ' testname="用户定义的变量" enabled="true">',
            '  <collectionProp name="Arguments.arguments"/>',
            "</elementProp>",
        ]
        raw_body = False

    props += [
        # 逐条写全（与 JMeter 录制一致）。**端口没写就留空**：留空 = 按协议的默认
        # 端口，硬填 80/443 反而会让"改成内网那台 8080"时多一处要改的地方
        f'<stringProp name="HTTPSampler.domain">{_esc(parts.hostname or "")}</stringProp>',
        f'<stringProp name="HTTPSampler.port">{_esc(str(parts.port or ""))}</stringProp>',
        f'<stringProp name="HTTPSampler.protocol">{_esc(parts.scheme or "")}</stringProp>',
        '<stringProp name="HTTPSampler.contentEncoding">UTF-8</stringProp>',
        f'<stringProp name="HTTPSampler.path">{_esc(path)}</stringProp>',
        f'<stringProp name="HTTPSampler.method">{_esc(rec.get("method") or "GET")}</stringProp>',
        '<boolProp name="HTTPSampler.follow_redirects">true</boolProp>',
        '<boolProp name="HTTPSampler.auto_redirects">false</boolProp>',
        '<boolProp name="HTTPSampler.use_keepalive">true</boolProp>',
        '<boolProp name="HTTPSampler.DO_MULTIPART_POST">false</boolProp>',
        '<stringProp name="HTTPSampler.embedded_url_re"></stringProp>',
        '<stringProp name="HTTPSampler.connect_timeout"></stringProp>',
        '<stringProp name="HTTPSampler.response_timeout"></stringProp>',
    ]
    if not raw_body and body_data:
        props.append('<boolProp name="HTTPSampler.postBodyRaw">false</boolProp>')

    kids = list(children)
    if headers:
        kids.insert(0, _header_manager(headers, "HTTP信息头管理器"))

    name = f"{rec.get('method') or 'GET'} {urlsplit(rec.get('url') or '').path or '/'}"
    return (
        "HTTPSamplerProxy",
        _gui("HTTPSamplerProxy", "HttpTestSampleGui", "HTTPSamplerProxy", name[:120]),
        props,
        kids or None,
    )


# ------------------------------------------------------------------ 主流程

def _clean_headers(rec: dict) -> List[Tuple[str, str]]:
    out = []
    for k, v in (rec.get("request_headers") or {}).items():
        lk = k.lower()
        if lk in _DROP_HEADERS or lk.startswith(":"):
            continue
        out.append((k, str(v)))
    return sorted(out)


def _apply_replacements(rec: dict, pairs: List[Tuple[str, str]]) -> dict:
    """把录到的动态值换成 ${变量}。字面替换，长值先换（见 replacement_map）。"""
    if not pairs:
        return rec
    rec = dict(rec)
    for old, new in pairs:
        if rec.get("url"):
            rec["url"] = rec["url"].replace(old, new)
        if rec.get("post_data"):
            rec["post_data"] = rec["post_data"].replace(old, new)
        if rec.get("request_headers"):
            rec["request_headers"] = {
                k: (str(v).replace(old, new)) for k, v in rec["request_headers"].items()
            }
    return rec


def build_jmx(
    records: List[dict],
    transactions: List[dict],
    plan_name: str = "录制脚本",
    threads: int = 1,
    ramp: int = 1,
    loops: int = 1,
    scope: Optional[dict] = None,
    exclude_types: Optional[List[str]] = None,
    exclude_hosts: Optional[List[str]] = None,
    only_transactions: bool = True,
    correlate: bool = True,
    once_only: Optional[List[int]] = None,
    once_only_ranges: Optional[List[dict]] = None,
    skip_transactions: Optional[List[int]] = None,
    by_request: Optional[List[int]] = None,
    datasets: Optional[List[dict]] = None,
    params: Optional[List[dict]] = None,
    variables: Optional[List[dict]] = None,
    correlations_off: Optional[List[str]] = None,
    correlations_on: Optional[List[str]] = None,
    correlations_rename: Optional[Dict[str, str]] = None,
    extract_rules: Optional[List[dict]] = None,
) -> Tuple[str, dict]:
    """生成 jmx 文本 + 一份说明（关联了什么、剔了多少条）。

    说明必须一起返回：自动关联再准也是猜的，用户得能逐条核对。

    导出前在界面上定的三件事：

        scope              `{"from": 请求id, "to": 请求id}`——**这次要调的脚本只
                           取这一段**。录一次常常连着录了好几段操作，做脚本时
                           只想要其中一段;范围外的请求按 `out_of_scope` 剔掉,
                           在剔除清单里照样列得出来（不是悄悄没了）
        once_only          这几个事务包进「仅一次控制器」（存量设置，界面不再产生）
        once_only_ranges   `[{"from": 请求id, "to": 请求id}]`——**从哪一条请求到
                           哪一条请求**这一段只跑一次。人划范围时想的是"登录这
                           一截"，那一截不一定与事务边界对齐，也可能整包着几个
                           事务，所以口径是区间不是勾选
        skip_transactions  这几个事务整段不导出（已经拿到 token、不想再登录）
        by_request         这几个事务**按请求统计**（不生成父采样）：统计表里
                           出的是它底下每条请求，吞吐量那列就是 QPS 而不是 TPS
        datasets           挂哪几份 CSV 数据文件（账号密码这类每轮换一个的值）
        params/variables   写死的值提成用户定义变量（见 params.py）
        correlations_on    **要这几条自动关联**（按 correlate.corr_key 认）。
                           自动关联一律默认不启用，只认这份清单，见 is_on
        correlations_off   存量设置：这几条不要（那时是默认全开）
        extract_rules      **人自己写的提取规则**：`{var_name, producer_id,
                           kind, expr}`。与自动认出来的完全平权——同一条
                           数据结构、同样挂提取器、同样把值换成 ${变量}，
                           区别只在规则是谁写的
        correlations_rename  给某几条关联改个名字（同上按 key 认）

    自动关联是猜出来的，所以**它必须是可否决、可改名的**：认错一条脚本照样能跑，
    跑的却是别人的会话。界面把关联与用户参数摆在同一张「变量」表里，关掉/改名
    经这两个参数回到这里——**只在这一步过滤，不改 find_correlations**：判据那边
    是"值真的被传了回去"这一条事实，用户的取舍是另一回事，混进去就说不清了。
    """
    exclude_types = list(exclude_types if exclude_types is not None else DEFAULT_EXCLUDE_TYPES)
    exclude_hosts = set(exclude_hosts or [])

    skipped_tx = {int(t) for t in (skip_transactions or [])}
    once_tx = {int(t) for t in (once_only or [])}

    # 「只跑一次」的范围：按**请求在录制里的次序**圈一段。用次序不用时间戳，
    # 因为界面上人是在请求列表里点起止两行，所见即所得；同一毫秒发出的并发请求
    # 用时间根本分不开（事务那边靠中点回避了这个问题，这里不需要——两端都是
    # 具体的某一条请求）
    order_of = {r["id"]: i for i, r in enumerate(records)}
    once_range_of: Dict[int, int] = {}    # 请求 id → 属于第几个范围
    warnings: List[str] = []
    for i, rg in enumerate(once_only_ranges or []):
        a, b = order_of.get(rg.get("from")), order_of.get(rg.get("to"))
        if a is None or b is None:
            warnings.append("有一段「只跑一次」的起止请求已经不在这次录制里，跳过了")
            continue
        lo, hi = min(a, b), max(a, b)
        for rec in records[lo:hi + 1]:
            once_range_of[rec["id"]] = i
    by_request_tx = {int(t) for t in (by_request or [])}

    tx_name = {t["id"]: t.get("name") or "" for t in transactions}

    # **被剔掉的要留清单，不能只留个数**：用户看到"类型 37、域名 12"没法判断该不该
    # 剔——那 37 条里混着一个业务接口他是看不出来的。清单同时是导出时那份剔除说明
    # 的数据源（脚本发出去之后，"这条为什么不在脚本里"要答得上来）
    kept, dropped_items = [], []
    dropped = {"out_of_scope": 0, "type": 0, "host": 0, "no_transaction": 0,
               "failed": 0, "skipped_transaction": 0}

    def drop(rec: dict, reason: str, detail: str = "") -> None:
        dropped[reason] += 1
        dropped_items.append({
            "id": rec.get("id"),
            "reason": reason,
            "detail": detail,
            "method": rec.get("method") or "",
            "url": rec.get("url") or "",
            "host": rec.get("url_host") or "",
            "type": rec.get("resource_type") or "Other",
            "status": rec.get("status"),
            "transaction": tx_name.get(rec.get("transaction_id"), ""),
        })

    # 取材范围：先按次序算出哪些请求在这一段里（不设就是全部）
    in_scope = None
    if scope and scope.get("from") is not None and scope.get("to") is not None:
        a, b = order_of.get(scope.get("from")), order_of.get(scope.get("to"))
        if a is None or b is None:
            warnings.append("选定的脚本范围里那两条请求已经不在这次录制里，本次按整份算")
        else:
            lo, hi = min(a, b), max(a, b)
            in_scope = {r["id"] for r in records[lo:hi + 1]}

    for rec in records:
        if in_scope is not None and rec["id"] not in in_scope:
            drop(rec, "out_of_scope")
            continue
        if only_transactions and not rec.get("transaction_id"):
            drop(rec, "no_transaction")
            continue
        if rec.get("transaction_id") in skipped_tx:
            drop(rec, "skipped_transaction")   # 事务名已经在 transaction 里了
            continue
        if (rec.get("resource_type") or "Other") in exclude_types:
            drop(rec, "type", rec.get("resource_type") or "Other")
            continue
        if rec.get("url_host") in exclude_hosts:
            drop(rec, "host", rec.get("url_host") or "")
            continue
        if rec.get("canceled") or (rec.get("error_text") and not rec.get("status")):
            drop(rec, "failed", rec.get("error_text") or "已取消")
            continue
        kept.append(rec)

    # ---------------------------------------------------------------- 关联
    #
    # **扫描在全量录制上做,不是在剔除之后的那批上做。** 首页发一个 token、
    # 登录带着它——而首页常常因为"只导出划进事务的请求"或按类型剔除而不在
    # 脚本里。在剔完的那批上扫,这条关联压根不会被发现,登录请求里就留着录制时
    # 那个写死的 token:脚本照样能跑,登录全部失败,界面上一个字都没有。
    #
    # 扫出来之后分三种:
    #   消费者没一条进脚本  → 丢掉,不报（对这份脚本没有意义,列出来只是噪音）
    #   产出者也在脚本里    → 正常挂提取器
    #   产出者被剔掉了      → **把产出者带回脚本**（不带回就等于留个写死的值），
    #                        并在剔除清单里说明是为了提取哪个变量而保留的
    kept_ids = {r["id"] for r in kept}
    all_correlations = find_correlations(records) if correlate else []
    correlations = []
    for c in all_correlations:
        cons = [x for x in c["consumers"] if x["request_id"] in kept_ids]
        if not cons:
            continue                      # 用它的请求一条都没进脚本
        correlations.append({**c, "consumers": cons})

    off = set(correlations_off or [])
    on = set(correlations_on or [])
    rename = dict(correlations_rename or {})

    def is_on(c: dict) -> bool:
        """**一律默认不启用，只认用户在「变量」表里勾上的那几条**（`correlations_on`）。

        关错一条脚本照样能跑（跑的是别人的会话，看不出来）；漏勾一条立刻登录
        失败，一眼看得见——两个方向代价不对等，所以默认全关。
        `off` 留着认存量设置（那时是默认全开、存"我不要这几条"）。

        与 `handlers/traffic.py` 的 `traffic_scan_variables` 必须是同一条口径。
        """
        return c.get("key") in on and c.get("key") not in off

    dropped_corr = [c for c in correlations if not is_on(c)]
    correlations = [c for c in correlations if is_on(c)]
    for c in correlations:
        new_name = (rename.get(c.get("key")) or "").strip()
        if new_name:
            c["var_name"] = new_name

    # 产出者不在脚本里的：带回来。**唯一的例外是它所属的事务被标了「不导出」**
    # ——那是用户故意不要那一段（多半配合「重发取值」自己填变量），程序硬塞回去
    # 就是跟他对着干，只报一句。
    by_id = {r["id"]: r for r in records}
    kept_for_extract: List[dict] = []
    for c in correlations:
        pid = c["producer_id"]
        if pid in kept_ids:
            continue
        rec = by_id.get(pid)
        if rec is None:
            continue
        if rec.get("transaction_id") in skipped_tx:
            warnings.append(
                f"变量 ${{{c['var_name']}}} 要从「{tx_name.get(rec.get('transaction_id'), '')}」"
                "里的一条请求提取，而那个事务标了不导出——脚本里这个值是写死的，"
                "压测多半会失败。要么把那个事务导出，要么用「重发取值」自己填一个值"
            )
            continue
        kept.append(rec)
        kept_ids.add(pid)
        kept_for_extract.append({"id": pid, "url": rec.get("url") or "",
                                 "var_name": c["var_name"]})
        # 它已经不算"被剔掉"了：从剔除清单里拿走，免得同一条既在脚本里又在
        # "没进去的"清单里，用户看着自相矛盾
        for it in list(dropped_items):
            if it["id"] == pid:
                dropped[it["reason"]] = max(0, dropped[it["reason"]] - 1)
                dropped_items.remove(it)
    if kept_for_extract:
        kept.sort(key=lambda r: r.get("wall_time") or 0)

    # 人自己写的规则：拿录制到的响应现跑一遍取到值，再看谁把这个值带回去了。
    # **与自动认的走同一条路**——取到值之后它就是一条普通的关联
    for rule in extract_rules or []:
        if not rule.get("var_name") or rule.get("producer_id") is None:
            continue
        rec = by_id.get(int(rule["producer_id"]))
        if rec is None:
            continue
        got = extract_value(rec, rule.get("kind") or "json", rule.get("expr") or "")
        if not got.get("ok"):
            warnings.append(f"变量 ${{{rule['var_name']}}} 的提取规则没取到值："
                            f"{got.get('error')}")
            continue
        cons = [c for c in consumers_of(records, got["value"], rec["id"])
                if c["request_id"] in kept_ids]
        if rec["id"] not in kept_ids:
            # 与自动关联同规矩：产出者不在脚本里就带回来，否则提取器没处挂
            if rec.get("transaction_id") in skipped_tx:
                warnings.append(f"变量 ${{{rule['var_name']}}} 要从一个标了"
                                "「不导出」的事务里提取，这次没生成它的提取器")
                continue
            kept.append(rec)
            kept_ids.add(rec["id"])
            kept_for_extract.append({"id": rec["id"], "url": rec.get("url") or "",
                                     "var_name": rule["var_name"]})
            kept.sort(key=lambda r: r.get("wall_time") or 0)
        correlations.append({
            "producer_id": rec["id"], "producer_url": rec.get("url"),
            "var_name": rule["var_name"], "kind": rule.get("kind") or "json",
            "expr": rule.get("expr") or "", "value": got["value"],
            "consumers": cons, "key": f"manual:{rule['var_name']}",
            "manual": True, "suspect": "",
        })

    repl = replacement_map(correlations)

    # 提取器挂到产出它的那条请求下面
    extractors: Dict[int, List[Tuple]] = {}
    for c in correlations:
        node = (
            _json_extractor(c["var_name"], c["expr"])
            if c["kind"] == "json"
            else _regex_extractor(c["var_name"], c["expr"], use_headers=(c["kind"] == "cookie"))
        )
        extractors.setdefault(c["producer_id"], []).append(node)

    # 脚本打的是哪几个站点：只为报告里说一句，**不再往「HTTP请求默认值」里塞**
    host_count: Dict[Tuple[str, str, str], int] = {}
    for rec in kept:
        p = urlsplit(rec.get("url") or "")
        key = (p.scheme or "http", p.hostname or "", str(p.port or ""))
        host_count[key] = host_count.get(key, 0) + 1

    # 把服务器发回来的动态值换成 ${变量}——**脚本对录制内容的改造只有这一类**，
    # 其余（头、体、路径、域名）一律照录
    replaced = [_apply_replacements(rec, repl.get(rec["id"], [])) for rec in kept]
    # 用户参数在自动关联**之后**替换：关联管的是服务器发回来的动态值，参数管的是
    # 人自己敲进去的值，两者不重叠（params.scan 会把关联认领过的排除掉）。
    # 顺序反过来的话，`${token}` 里的字符可能被某个参数值切中而被二次替换
    from .params import (apply as _apply_params, counters_of as _counters_of,
                         variables_of as _vars_of)
    user_vars = list(variables or []) or _vars_of(params or [])
    if params:
        replaced = _apply_params(replaced, params)
    # **不提全局信息头管理器**：每条请求各带各的完整头，与 JMeter 自己录出来的
    # 一样。曾经把"所有请求都带且值相同"的头提到全局、每条只留差异——脚本是短了，
    # 但打开一条请求看不到它真正发出去的头，跟录制记录逐字对不上，改一条还得记着
    # 上面还有一层。**域名端口协议仍在「HTTP请求默认值」一处**（同域的 sampler
    # 留空不重复填）——那是换环境要改的东西，跟"这条请求发了什么"是两回事。

    # 请求按事务分组；事务外的请求在 only_transactions=False 时收进「未归事务」
    by_tx: Dict[Optional[int], List[dict]] = {}
    for rec in replaced:
        by_tx.setdefault(rec.get("transaction_id"), []).append(rec)

    def sampler_nodes(recs: List[dict]) -> List[Tuple]:
        nodes = []
        for r in recs:
            headers = _clean_headers(r)
            nodes.append(_sampler(r, headers, extractors.get(r["id"], [])))
        return nodes

    # 事务可以嵌套（界面上「开始子事务」划出来的），jmx 里的事务控制器跟着嵌套。
    # 一个事务的孩子 = 它自己直属的请求 + 它的子事务，**两者按时间穿插**，
    # 不能先把请求全列完再列子事务——那样脚本的执行顺序就跟录制时不一样了。
    children_of: Dict[Optional[int], List[dict]] = {}
    for t in transactions:
        children_of.setdefault(t.get("parent_id"), []).append(t)

    def tx_requests(t: dict) -> List[dict]:
        """这个事务连同子孙的全部请求（进了脚本的那些）。"""
        out = list(by_tx.get(t["id"], []))
        for s in children_of.get(t["id"], []):
            out.extend(tx_requests(s))
        return out

    def range_of_tx(t: dict) -> Optional[int]:
        """整个事务是不是**完整地**落在某一段「只跑一次」里。

        完整落入 → 仅一次控制器包在事务**外面**（事务每轮不会多出一条耗时 0 的
        采样，平均响应时间不被稀释）。只落入一截 → 返回 None，由 `tx_node` 在
        事务**内部**包住那几条请求——登录接口混在别的事务里正是这种情形，它合法，
        只是要说一句：这个事务本身每轮照跑，只有圈中的那几条不再重复。
        """
        reqs = tx_requests(t)
        if not reqs:
            return None
        idx = {once_range_of.get(r["id"]) for r in reqs}
        if len(idx) == 1:
            return next(iter(idx))
        if idx - {None}:
            n = sum(1 for r in reqs if once_range_of.get(r["id"]) is not None)
            warnings.append(
                f"事务「{t.get('name')}」里有 {n}/{len(reqs)} 条请求在「只跑一次」"
                "的范围里：这几条第一轮之后不再发，事务本身每轮照跑。"
                "想整段只跑一次的话，把范围划到事务的头尾两条上"
            )
        return None

    def group_once(seq: List[Tuple[Optional[int], Tuple]]) -> List[Tuple]:
        """把**连续落在同一段范围里**的节点合并包进一个仅一次控制器。

        合并而不是各包各的：用户划的是一段，脚本里就该是一个控制器装着这一段，
        跟他在列表上看到的那一截对得上。
        """
        out: List[Tuple] = []
        buf: List[Tuple] = []
        cur: Optional[int] = None
        for ri, node in seq:
            if ri is not None and ri == cur:
                buf.append(node)
                continue
            if buf:
                out.append(_once_only(buf))
                buf = []
            if ri is None:
                out.append(node)
                cur = None
            else:
                buf, cur = [node], ri
        if buf:
            out.append(_once_only(buf))
        return out

    def tx_node(t: dict) -> Tuple:
        # 这个事务整个落在某段范围里 → 由**上一层**把它包起来，里面就不再逐条包
        whole_tx_once = range_of_tx(t) is not None
        own = by_tx.get(t["id"], [])
        subs = children_of.get(t["id"], [])
        mixed = (
            [(r.get("wall_time") or 0, "r", r) for r in own]
            + [(s.get("started_at") or 0, "t", s) for s in subs]
        )
        seq: List[Tuple[Optional[int], Tuple]] = []
        for _, kind, obj in sorted(mixed, key=lambda x: x[0]):
            if kind == "r":
                # 事务整体在范围里时，仅一次控制器包在事务**外面**（由上一层的
                # group_once 干），这里就不再逐条包了——包在里面的话事务控制器
                # 每轮多一条耗时 0 的采样，那个事务的平均响应时间会被稀释
                ri = None if whole_tx_once else once_range_of.get(obj["id"])
                seq.append((ri, sampler_nodes([obj])[0]))
            else:
                ri = None if whole_tx_once else range_of_tx(obj)
                seq.append((ri, tx_node(obj)))
        node = _transaction_controller(t["name"], group_once(seq),
                                       parent=t["id"] not in by_request_tx)
        return _once_only([node]) if t["id"] in once_tx else node

    def has_content(t: dict) -> bool:
        """自己没请求、子孙也没有的事务不进脚本（用户划了但那一段什么都没发生）。"""
        return bool(by_tx.get(t["id"])) or any(
            has_content(s) for s in children_of.get(t["id"], [])
        )

    roots = [t for t in sorted(children_of.get(None, []), key=lambda t: t.get("started_at") or 0)
             if t["id"] not in skipped_tx and has_content(t)]

    children: List[Tuple] = [_cookie_manager()]
    # 数据文件放最前面：配置元件的先后不影响执行，但看脚本的人第一眼就该看到
    # "这个计划的数据从哪来"
    for ds in datasets or []:
        if ds.get("file") and ds.get("variables"):
            children.insert(0, _csv_data_set(ds["file"], ds["variables"],
                                             ds.get("name") or ""))
    # 「唯一编号」那一档的计数器，跟数据文件摆一起——它们回答的是同一个问题
    for c in _counters_of(params or []):
        children.insert(0, _counter_config(c["name"], c["start"], c["format"],
                                           c["per_user"]))

    # 为提取变量而带回来的请求（首页发 token 那种），如果它本来就没划进事务，
    # **得给它一个容器**——否则 `only_transactions=True` 时它照样进不了脚本，
    # 带回来等于没带。放在最前面：它产出的值后面才有人用，位置天然是对的
    extract_ids = {k["id"] for k in kept_for_extract}
    loose_all = by_tx.get(None) or []
    pre = [r for r in loose_all if r["id"] in extract_ids]
    rest = [r for r in loose_all if r["id"] not in extract_ids]
    if pre and only_transactions:
        children.append(_transaction_controller(
            "前置请求（提取变量用）",
            group_once([(once_range_of.get(r["id"]), sampler_nodes([r])[0])
                        for r in pre])))
    else:
        rest = loose_all      # 全都导出时不必单列，按原样归「未归事务」

    # 顶层的事务同样走一遍：一段「只跑一次」整包着两个事务时，它们进同一个
    # 仅一次控制器（与用户在列表上划的那一截一一对应）
    children.extend(group_once([(range_of_tx(t), tx_node(t)) for t in roots]))
    if not only_transactions and rest:
        # 事务外的请求也能被范围圈住——**录制时压根没划事务**时全部请求都在这里，
        # 而"登录那一截只跑一次"恰恰是这种情况下最需要的
        loose = [(once_range_of.get(r["id"]), sampler_nodes([r])[0])
                 for r in rest]
        children.append(_transaction_controller("未归事务", group_once(loose)))

    children.append(_result_collector())

    b = _Builder()
    b.raw(0, '<?xml version="1.0" encoding="UTF-8"?>')
    b.raw(0, '<jmeterTestPlan version="1.2" properties="5.0" jmeter="5.5">')
    b.raw(1, "<hashTree>")
    b.node(
        2, "TestPlan",
        _gui("TestPlan", "TestPlanGui", "TestPlan", plan_name),
        _test_plan_body(f"由 macClient 流量录制生成，共 {len(kept)} 个请求", user_vars),
        [("ThreadGroup",
          _gui("ThreadGroup", "ThreadGroupGui", "ThreadGroup", "线程组"),
          _thread_group_body(threads, ramp, loops),
          children)],
    )
    b.raw(1, "</hashTree>")
    b.raw(0, "</jmeterTestPlan>")

    report = {
        "n_samplers": len(kept),
        "n_transactions": sum(1 for t in transactions if by_tx.get(t["id"])),
        "dropped": dropped,
        "dropped_items": dropped_items,
        # 「只跑一次」的范围与事务对不齐之类的话要说出来（去重：同一个事务在
        # 组装时会被问到两次——上一层判要不要包它、它自己判要不要逐条包）
        "warnings": list(dict.fromkeys(warnings)),
        # 脚本里涉及哪些站点（多的排前面）。**不再有「HTTP请求默认值」**，
        # 每条请求自带域名端口，这里只是让用户一眼看出脚本打的是哪几个地方
        "hosts": [{"host": f"{k[0]}://{k[1]}" + (f":{k[2]}" if k[2] else ""), "n": v}
                  for k, v in sorted(host_count.items(), key=lambda x: -x[1])],
        "correlations": [
            {
                "key": c.get("key"),
                "var_name": c["var_name"],
                "kind": c["kind"],
                "expr": c["expr"],
                "value": c["value"][:120],
                "producer_id": c["producer_id"],
                "producer_url": c["producer_url"],
                "n_consumers": len(c["consumers"]),
            }
            for c in correlations
        ],
        # 为了提取变量而带回脚本的请求（本来按剔除规则不该在里面）。
        # **必须报出来**：用户勾了"只导出划进事务的请求"，脚本里却多出一条，
        # 不说的话他会以为剔除没生效
        "kept_for_extract": kept_for_extract,
        # 用户关掉的那几条也要报回去：界面上「变量」表要显示"这条认出来了，
        # 但你把它关了"，否则关掉之后那一行就消失了，像是没认出来过
        "correlations_off": [
            {"key": c.get("key"), "var_name": c["var_name"], "kind": c["kind"],
             "value": c["value"][:120], "producer_url": c["producer_url"],
             "n_consumers": len(c["consumers"]), "suspect": c.get("suspect", "")}
            for c in dropped_corr
        ],
    }
    return b.text(), report


# 剔除说明的抬头：reason → 人话 + 为什么会剔
DROP_REASONS = {
    "out_of_scope": ("不在选定的脚本范围里", "这次只取录制里的一段，范围外的没进脚本"),
    "no_transaction": ("不在任何事务里", "勾了「只导出划进事务的请求」，这些落在事务之外"),
    "skipped_transaction": ("所属事务标了不导出", "整段不进脚本（多半是登录，改成重发取值了）"),
    "type": ("资源类型被剔除", "静态资源之类，在「剔除类型」里勾掉的"),
    "host": ("域名被屏蔽", "第三方统计 / CDN，在「屏蔽域名」里勾掉的"),
    "failed": ("录制时就没成功", "请求被取消或没拿到响应，回放没有意义"),
}

NOTE_MAX_PER_REASON = 500


def drop_note(report: dict, plan_name: str = "") -> str:
    """导出脚本时一起写的**剔除说明**（纯文本，跟着脚本走）。

    脚本发出去、归了档之后，"录的时候明明有这个请求，脚本里怎么没有"是一定会
    被问到的。答案在导出那一刻是清楚的（勾了哪些剔除），过两周谁也说不上来，
    所以当场写下来放在脚本旁边。**只说事实**：哪条、为什么被剔，不做判断。
    """
    d = report.get("dropped") or {}
    items = report.get("dropped_items") or []
    lines = [
        f"脚本：{plan_name or '（未命名）'}",
        f"生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"进脚本的请求：{report.get('n_samplers', 0)} 条，事务 {report.get('n_transactions', 0)} 个",
        f"没进脚本的请求：{len(items)} 条",
        "",
    ]
    if not items:
        lines.append("这次录制的请求全部进了脚本。")
        return "\n".join(lines) + "\n"

    by_reason: Dict[str, List[dict]] = {}
    for it in items:
        by_reason.setdefault(it["reason"], []).append(it)

    for reason, group in sorted(by_reason.items(), key=lambda kv: -len(kv[1])):
        label, why = DROP_REASONS.get(reason, (reason, ""))
        lines.append(f"── {label}（{len(group)} 条）")
        if why:
            lines.append(f"   {why}")
        for it in group[:NOTE_MAX_PER_REASON]:
            extra = f"  [{it['detail']}]" if it.get("detail") else ""
            tx = f"  事务：{it['transaction']}" if it.get("transaction") else ""
            lines.append(f"   {it['method']:<6}{it['url']}{extra}{tx}")
        if len(group) > NOTE_MAX_PER_REASON:
            lines.append(f"   …… 另有 {len(group) - NOTE_MAX_PER_REASON} 条同类未列出")
        lines.append("")

    off = report.get("correlations_off") or []
    if off:
        lines.append(f"── 你关掉的自动关联（{len(off)} 条）")
        lines.append("   这些值没有做成变量，脚本里写的是录制时的原值")
        for c in off:
            lines.append(f"   {c.get('var_name')}  来自 {c.get('producer_url')}")
        lines.append("")
    return "\n".join(lines) + "\n"
