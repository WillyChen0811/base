"""自动关联：找出"服务端生成、后续请求又用上"的动态值。

压测脚本录完不能直接跑，卡的永远是同一件事：登录返回的 token、页面里的 csrf、
下单拿到的单号——录制时是一个具体值，回放时必须现取现用。这一步就是把这些值
找出来，在产出它的那条请求下面挂个提取器，把后面用到它的地方换成 `${变量}`。

**判据是"值真的被传了回去"，不是"名字像 token"**。按名字猜会漏掉叫 `t`、`k`、
`_v` 的，也会把名字带 token 却根本没人用的常量抓进来。所以流程是反的：
先从响应里取出所有候选值，再去后面的请求里找谁原样带了它，找到才算数。

四条闸门，缺一条就会误报（都是压测脚本里最难查的那种错——脚本能跑，但跑的是
另一个人的会话）：

1. **短值不算**：默认 8 字符起。`1`、`true`、`zh-CN` 到处都是，关联上纯属巧合。
2. **产出之前就出现过的不算**：那是用户自己填的（账号、查询关键词），
   来源是输入不是响应，替成变量就把测试数据写死成了别人的。
3. **只走 Cookie 头的不算**：JMeter 的 Cookie 管理器自己会维护，
   再挂一个提取器就是两套机制打架。
4. **同一个值只关联一次，认第一个产出它的响应**：token 会在后续响应里反复出现，
   但那时它早已在更早的请求里露过面，被第 2 条闸门挡住——所以"第一次"就是
   唯一一次，不需要额外的择优规则。
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote

# 候选值的最小长度。低于这个长度的"关联"基本都是巧合。
MIN_VALUE_LEN = 8
# 单条响应最多取多少个候选值，防止超大 JSON 把分析拖死
MAX_CANDIDATES_PER_RESPONSE = 120
# 参与分析的响应体上限
MAX_BODY_SCAN = 512 * 1024
# 整次分析最多验多少个候选值。这是最后一道保险，正常走不到——绝大多数候选在
# "它压根没被任何请求带回去过"那一步就淘汰了（见 find_correlations 里的粗筛）。
MAX_CANDIDATE_BUDGET = 50000

# 这些值即便够长也不是动态值
_STOPWORDS = {
    "application/json", "text/html", "no-cache", "keep-alive", "utf-8",
    "gzip, deflate, br", "XMLHttpRequest", "no-store", "max-age=0",
}

# 变量名清理
_SAFE_NAME = re.compile(r"[^0-9a-zA-Z_]")

# HTML 标记自己的属性名。它们的值讲的是**页面长什么样**，不是**服务端给了你什么**，
# 一条都不该当动态值。**只对非 JSON 响应的正则候选生效**——JSON 里的
# `$.result[0].name` 是实打实的数据，不能跟着一起挡。
#
# 真实录制打出来的（一份老式服务端渲染的页面）：79 条自动关联里 60 多条是这类，
# 其中 `contentType="application/x-www-form-urlencoded"` 会被替换进后面 7 条请求的
# Content-Type 头，脚本当场跑不通。隐藏域里的 csrf token 走的是 `value="…"`，
# 不在这份名单上，照样认得出来。
_MARKUP_ATTRS = {
    "class", "classname", "id", "for", "name", "type", "href", "src", "rel",
    "style", "alt", "title", "target", "method", "action", "enctype", "accept",
    "charset", "lang", "media", "width", "height", "size", "placeholder",
    "role", "xmlns", "integrity", "crossorigin", "content", "contenttype",
    "datatype", "dataname", "align", "valign", "border", "colspan", "rowspan",
    "cellpadding", "cellspacing", "onclick", "cursor", "color", "bgcolor",
}


def _is_markup_attr(name: str) -> bool:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower()) in _MARKUP_ATTRS


def _walk_json(node: Any, path: str, out: List[Tuple[str, str]], depth: int = 0,
               min_len: int = MIN_VALUE_LEN) -> None:
    """把 JSON 摊成 (jsonpath, 值) 列表。只要标量，容器本身不作候选。

    `min_len` 自动扫描时用默认的 8（短值关联上纯属巧合），**人手工指定规则时传 1**
    ——他指名要的那个位置，不该被一条为了防误报而设的闸门挡住。
    """
    if len(out) >= MAX_CANDIDATES_PER_RESPONSE or depth > 12:
        return
    if isinstance(node, dict):
        for k, v in node.items():
            _walk_json(v, f"{path}.{k}", out, depth + 1, min_len)
    elif isinstance(node, list):
        for i, v in enumerate(node[:20]):
            _walk_json(v, f"{path}[{i}]", out, depth + 1, min_len)
    elif isinstance(node, (str, int)) and not isinstance(node, bool):
        s = str(node)
        if len(s) >= min_len and s not in _STOPWORDS:
            out.append((path, s))


def _set_cookie_values(headers: Dict[str, Any],
                       min_len: int = MIN_VALUE_LEN) -> List[Tuple[str, str]]:
    """从 Set-Cookie 里取 (cookie 名, 值)。"""
    out = []
    for k, v in (headers or {}).items():
        if k.lower() != "set-cookie":
            continue
        for line in str(v).split("\n"):
            pair = line.split(";", 1)[0].strip()
            if "=" not in pair:
                continue
            name, _, val = pair.partition("=")
            val = val.strip()
            if len(val) >= min_len and val not in _STOPWORDS:
                out.append((name.strip(), val))
    return out


def _candidates(rec: dict) -> List[dict]:
    """一条响应能产出哪些候选值。"""
    out: List[dict] = []

    for name, val in _set_cookie_values(rec.get("response_headers") or {}):
        out.append({"kind": "cookie", "name": name, "expr": name, "value": val})

    body = rec.get("body")
    if not body or len(body) > MAX_BODY_SCAN:
        return out

    mime = (rec.get("mime_type") or "").lower()
    stripped = body.lstrip()
    looks_json = "json" in mime or stripped[:1] in ("{", "[")

    if looks_json:
        try:
            data = json.loads(body)
        except (ValueError, TypeError):
            data = None
        if data is not None:
            pairs: List[Tuple[str, str]] = []
            _walk_json(data, "$", pairs)
            for path, val in pairs:
                out.append({
                    "kind": "json",
                    "name": path.rsplit(".", 1)[-1].split("[")[0] or "value",
                    "expr": path,
                    "value": val,
                })
            return out

    # 非 JSON（HTML 里的隐藏域、内联脚本里的常量）：留给正则提取器
    for m in re.finditer(
        r"""["'\s]([A-Za-z_][A-Za-z0-9_\-]{1,40})["']?\s*[:=]\s*["']([^"'<>\s]{%d,200})["']"""
        % MIN_VALUE_LEN,
        body[:MAX_BODY_SCAN],
    ):
        name, val = m.group(1), m.group(2)
        if val in _STOPWORDS or _is_markup_attr(name):
            continue
        out.append({"kind": "regex", "name": name, "expr": "", "value": val})
        if len(out) >= MAX_CANDIDATES_PER_RESPONSE:
            break
    return out


def _haystack(rec: dict) -> str:
    """一条请求里"可能引用了动态值"的全部文本。

    URL 要连解码后的一起看：值被 urlencode 过时原样搜是搜不到的。
    """
    parts = [rec.get("url") or ""]
    url = rec.get("url") or ""
    if "%" in url:
        parts.append(unquote(url))
    for k, v in (rec.get("request_headers") or {}).items():
        parts.append(f"{k}: {v}")
    if rec.get("post_data"):
        parts.append(rec["post_data"])
        if "%" in rec["post_data"]:
            parts.append(unquote(rec["post_data"]))
    return "\n".join(parts)


def _where_used(rec: dict, value: str) -> List[str]:
    """值出现在这条请求的哪些位置——只走 Cookie 头的要整条丢掉。"""
    spots = []
    url = rec.get("url") or ""
    if value in url or (("%" in url) and value in unquote(url)):
        spots.append("url")
    for k, v in (rec.get("request_headers") or {}).items():
        if value in str(v):
            spots.append("cookie" if k.lower() == "cookie" else "header")
    body = rec.get("post_data") or ""
    if value in body or (("%" in body) and value in unquote(body)):
        spots.append("body")
    return spots


# 看着像"引用"而不是"凭证"的值：完整 URL、静态资源路径，以及**页面里写死的
# 接口地址**（`select/view/list`、`personnel/addXmanInfo`、`frame/index?__layout=1`）。
#
# **真实录制打出来的**：首页 HTML 里的 `<script src="/assets/index-Bfi9d_pR.js">`
# 会被认成关联——因为浏览器随后确实"带着这段路径"去请求了那个 js 文件，
# 判据("值真的被送回去了")在这里是成立的，只是它是引用不是动态值。
# 相对写法同理，而且后果更难看：它被替换进的是**请求路径**，导出的脚本里
# 一排 `/phip-web/${url}`、`/phip-web/${addUrl}`，一眼看不出脚本在打哪个接口。
#
# **不直接丢**：重定向地址、下载链接、RESTful 的资源号确实可能是动态生成的，
# 所以标出来默认不启用，由人点（与"宁可多报不静默兜底"同一条）。
_URLISH = re.compile(r"^(https?://|//)")
# 路径形状：至少两段、只由路径字符组成，可以带查询串。
# 凭证极少长这样——base64 的 `+`/`=` 填充、JWT 的 `.` 三段都不符合这个形状。
_PATHISH = re.compile(
    r"^/?[A-Za-z0-9_\-.]+(?:/[A-Za-z0-9_\-.]*)+(?:\?[A-Za-z0-9_\-.=&%]*)?$")


def suspect_reason(value: str) -> str:
    """这条关联可疑吗？返回一句人话，不可疑返回空串。"""
    v = (value or "").strip()
    if _URLISH.match(v):
        return "看着是个网址，多半是页面里的引用而不是动态凭证"
    if _PATHISH.match(v):
        return "看着是个接口地址或资源路径，多半是页面里写死的地址而不是动态凭证"
    return ""


def _var_name(raw: str, used: set) -> str:
    name = _SAFE_NAME.sub("_", raw or "var").strip("_") or "var"
    if name[0].isdigit():
        name = "v_" + name
    base, i = name, 2
    while name in used:
        name = f"{base}_{i}"
        i += 1
    used.add(name)
    return name


def _regex_for(body: str, value: str) -> Optional[str]:
    """给非 JSON 响应造一个带左右边界的正则。

    只取值前后各 20 字符做锚，锚太长会被响应里的无关变化打断。
    """
    idx = body.find(value)
    if idx < 0:
        return None
    left = body[max(0, idx - 20):idx]
    right = body[idx + len(value):idx + len(value) + 20]
    left = re.escape(left[-20:])
    right = re.escape(right[:20])
    return f"{left}(.+?){right}" if right else f"{left}(.+?)[\"'<\\s]"


def corr_key(c: dict) -> str:
    """一条关联的**身份**：产出它的请求 + 提取方式 + 表达式。

    界面上「这条我不要」「这条改个名」要能跨两次扫描认回同一条，而变量名本身
    正是用户可以改的东西，不能拿它当身份；值也不行（重新录一遍值就变了）。
    """
    return f"{c.get('producer_id')}:{c.get('kind')}:{c.get('expr')}"


def find_correlations(records: List[dict]) -> List[dict]:
    """主入口。records 按 seq 升序，来自 TrafficStore.load_for_export。

    返回每条关联：
      producer_id  产出它的请求（提取器挂这条下面）
      var_name     变量名
      kind         json | regex | cookie
      expr         JSONPath 或 正则
      value        录制时的原值（替换时按它做字面替换）
      consumers    [{request_id, spots}]
    """
    # 每个值最早出现在哪条请求里（判"这是用户填的还是服务端给的"）
    first_seen_in_request: Dict[str, int] = {}
    haystacks: Dict[int, str] = {}
    for rec in records:
        haystacks[rec["id"]] = _haystack(rec)

    # 粗筛用的全量请求文本，**只拼一次**。列表接口一屏能返回几百个 ID，它们
    # 一个都不会被送回服务端；先在这里一把淘汰掉，剩下的才值得逐条定位。
    # 少了这一步，一次两千条的录制导出要跑几分钟。
    all_request_text = "\n".join(haystacks.values())

    correlations: List[dict] = []
    used_names: set = set()
    # 同一个值只关联一次，认第一个产出它的响应
    claimed: Dict[str, dict] = {}
    budget = MAX_CANDIDATE_BUDGET

    def seen_before(value: str, upto: int) -> bool:
        """这个值在第 upto 条（含）之前的请求里出现过吗？

        **逐条短路，不能把前面所有 haystack 拼成一个大字符串**：那样每条记录都要
        重拼一次，两千条请求就是几个 GB 的字符串搬运，导出会卡死在这里。
        """
        for r in records[: upto + 1]:
            if value in haystacks[r["id"]]:
                return True
        return False

    for i, rec in enumerate(records):
        if budget <= 0:
            break
        cands = _candidates(rec)
        if not cands:
            continue

        for cand in cands:
            if budget <= 0:
                break
            budget -= 1
            value = cand["value"]
            if value in claimed:
                continue
            # 粗筛：从没被任何请求带回去过，就不是关联值（绝大多数候选死在这里）
            if value not in all_request_text:
                continue
            # 产出之前就出现过 = 用户自己填的，不是服务端生成
            if seen_before(value, i):
                continue

            consumers = []
            for later in records[i + 1:]:
                if value not in haystacks[later["id"]]:
                    continue
                spots = _where_used(later, value)
                if not spots or set(spots) == {"cookie"}:
                    # 纯 Cookie 交给 JMeter 的 Cookie 管理器
                    continue
                consumers.append({"request_id": later["id"], "spots": spots})

            if not consumers:
                continue

            expr = cand["expr"]
            if cand["kind"] == "regex":
                expr = _regex_for(rec.get("body") or "", value) or ""
                if not expr:
                    continue

            claimed[value] = {
                "producer_id": rec["id"],
                "producer_url": rec.get("url"),
                "var_name": cand["name"],
                "kind": cand["kind"],
                "expr": expr,
                "value": value,
                "consumers": consumers,
            }

    for item in claimed.values():
        item["var_name"] = _var_name(item["var_name"], used_names)
        item["key"] = corr_key(item)
        # **存疑的照样列出来，只是默认不启用**（见 suspect_reason）
        item["suspect"] = suspect_reason(item["value"])
        correlations.append(item)

    correlations.sort(key=lambda c: c["producer_id"])
    return correlations


def replacement_map(correlations: List[dict]) -> Dict[int, List[Tuple[str, str]]]:
    """整理成 {请求 id: [(原值, "${变量}")]}，jmx 生成时逐条做字面替换。

    同一条请求里可能引用多个变量，**长值排前面**：短值是长值的子串时先换短的
    会把长值切碎（`abc123` 与 `abc123def456` 并存是常事）。
    """
    out: Dict[int, List[Tuple[str, str]]] = {}
    for c in correlations:
        for con in c["consumers"]:
            out.setdefault(con["request_id"], []).append((c["value"], "${%s}" % c["var_name"]))
    for pairs in out.values():
        pairs.sort(key=lambda p: len(p[0]), reverse=True)
    return out


# ------------------------------------------------------------------ 手工规则
#
# 自动关联本质上就是**一条提取规则 + 用到这个值的那些请求**。人自己写一条也是
# 同样的东西，所以走同一套数据结构（find_correlations 的那一份），只是 producer
# 与 expr 由人指定。有了它，「变量」表里自动认的和手工加的完全平权。

def extract_value(rec: dict, kind: str, expr: str) -> dict:
    """拿**录制到的那条真实响应**跑一遍规则，看提到什么。

    这是 JMeter GUI 做不到的事——它手上没有响应数据，规则对不对只能靠跑一次
    压测去试。所以"试一下"是这套东西最值钱的地方，规则写错当场就看得见。
    """
    kind = (kind or "json").lower()
    if kind == "cookie":
        for name, val in _set_cookie_values(rec.get("response_headers") or {}, 1):
            if name == expr:
                return {"ok": True, "value": val}
        return {"ok": False, "error": f"这条响应的 Set-Cookie 里没有 {expr}"}

    body = rec.get("body") or ""
    if not body:
        return {"ok": False, "error": "这条响应没有记录正文（可能是二进制或被跳过了）"}

    if kind == "json":
        try:
            data = json.loads(body)
        except (ValueError, TypeError):
            return {"ok": False, "error": "这条响应不是 JSON，改用正则试试"}
        pairs: List[Tuple[str, str]] = []
        _walk_json(data, "$", pairs, 0, 1)
        for path, val in pairs:
            if path == expr:
                return {"ok": True, "value": val}
        return {"ok": False, "error": f"这条响应里没有 {expr} 这个位置"}

    try:
        m = re.search(expr, body)
    except re.error as e:
        return {"ok": False, "error": f"正则写错了：{e}"}
    if not m:
        return {"ok": False, "error": "这个正则在响应里没匹配到"}
    return {"ok": True, "value": m.group(1) if m.groups() else m.group(0)}


def consumers_of(records: List[dict], value: str, after_id: int) -> List[dict]:
    """这个值被后面哪几条请求带回去了（**只看产出之后的**）。

    与自动关联同一段判定：只走 Cookie 头的不算（交给 JMeter 的 Cookie 管理器）。
    """
    out = []
    hit = False
    for rec in records:
        if rec["id"] == after_id:
            hit = True
            continue
        if not hit or not value:
            continue
        if value not in _haystack(rec):
            continue
        spots = _where_used(rec, value)
        if not spots or set(spots) == {"cookie"}:
            continue
        out.append({"request_id": rec["id"], "spots": spots,
                    "url": rec.get("url") or "", "method": rec.get("method") or ""})
    return out


def rule_for(rec: dict, value: str) -> dict:
    """选中一段文本 → 给它配一条提取规则（JSON 路径优先，退回正则/Cookie）。

    人在响应原文里划一段，剩下的该由程序补——让人自己写 JSONPath 或正则，
    这个功能就只有会写的人能用了。
    """
    for name, val in _set_cookie_values(rec.get("response_headers") or {}, 1):
        if val == value:
            return {"kind": "cookie", "expr": name, "name": name}
    body = rec.get("body") or ""
    stripped = body.lstrip()
    if "json" in (rec.get("mime_type") or "").lower() or stripped[:1] in ("{", "["):
        try:
            data = json.loads(body)
        except (ValueError, TypeError):
            data = None
        if data is not None:
            pairs: List[Tuple[str, str]] = []
            _walk_json(data, "$", pairs, 0, 1)
            for path, val in pairs:
                if val == value:
                    return {"kind": "json", "expr": path,
                            "name": path.rsplit(".", 1)[-1].split("[")[0] or "var"}
    expr = _regex_for(body, value)
    if expr:
        return {"kind": "regex", "expr": expr, "name": "var"}
    return {"kind": "", "expr": "", "name": "",
            "error": "这段文本在响应里定位不到，换一段试试"}
