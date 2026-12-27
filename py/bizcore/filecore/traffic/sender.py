"""手工发包（内置的简易 Postman）。

**这一页与录制页的分工**：录制是"把发生过的事记下来"，这里是"我自己造一条
请求发出去看看"。两边最后汇到同一个地方——`as_record` 把手工请求拼成与录制
记录一模一样的形状，于是 `build_jmx` / 调试页 / 变量扫描一件都不用重写。

## 自动补头：补，但必须让人看见补了什么

Postman 之所以"比 JMeter 好用"，是它替你补了 Content-Type、User-Agent、
Accept 这些头。**但它把补的头藏在折叠区里**，于是在 Postman 里调通的请求
转成 JMeter 就少一批头、跑不通，而界面上没有任何迹象——排查这种问题要拿
抓包工具比对报文才看得出来。

所以这里的规矩是：**照补，但一条条摆出来**（`auto_headers` 返回的是带
`why` 的清单，界面直接渲染成可勾掉、可改的行），导出 jmx 时这些头**原样
实体化**写进信息头管理器。这样"界面上看到的报文"就是"jmx 里发出去的报文"。

与 `build_jmx` 那条"每条请求自足、完整请求头全写在它自己身上"是同一条。

## 编码

`Content-Type` 里的 charset 与 JMeter 的 `contentEncoding` 是两回事，
**都要有**：前者告诉服务器怎么解，后者决定字节怎么写出去。body 里有非
ASCII 时自动补的 Content-Type 一律带 `charset=UTF-8`；jmx 那边
`jmx._sampler` 固定写 `contentEncoding=UTF-8`，两处对齐。
"""
from __future__ import annotations

import http.cookiejar
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple

# 发包超时。界面在等，挂住比失败更难受（与 traffic.replayRequest 同口径）
TIMEOUT = 30
# 响应最多读这么多，防一个下载接口把界面撑爆
MAX_BODY = 2 * 1024 * 1024

DEFAULT_UA = "FileCore/1.0"

# 这几个头由发包这一层自己算，用户改了也没用，所以标出来但不让编辑
COMPUTED = ("host", "content-length")


def guess_content_type(body: str) -> str:
    """按 body 的样子猜 Content-Type。

    只猜三种常见的，猜不出就不补——**猜错比不猜更糟**：不补的话用户一眼
    看得见"没有 Content-Type"，补错了他会以为已经对了。
    """
    s = (body or "").strip()
    if not s:
        return ""
    if s[0] in "{[":
        try:
            json.loads(s)
            return "application/json"
        except ValueError:
            return ""
    if s.startswith("<"):
        return "application/xml"
    # a=1&b=2 这种表单串：全是 k=v 用 & 连起来，且没有空格
    if re.fullmatch(r"[^\s=&]+=[^\s=&]*(&[^\s=&]+=[^\s=&]*)*", s):
        return "application/x-www-form-urlencoded"
    return ""


def _needs_charset(body: str) -> bool:
    """body 里有非 ASCII 就得声明 charset。

    这一条是踩出来的：`Content-Type: application/json` 不带 charset 时，
    JMeter 按 ISO-8859-1 把中文写出去，服务器收到一串乱码，而请求照样
    200，只是业务上匹配不到。
    """
    return any(ord(c) > 127 for c in (body or ""))


def auto_headers(method: str, url: str, headers: Optional[Dict[str, str]] = None,
                 body: str = "") -> List[dict]:
    """算出"还该补哪些头"，一条条带着理由返回。

    **只补用户没写的**——他显式写了的一概不动，哪怕写得不对（他可能正是
    要试那个不对的值）。

    返回 `[{name, value, why}]`，界面把它们和用户自己填的头并成一张表，
    自动来的标一句灰字。
    """
    have = {k.lower() for k in (headers or {})}
    out: List[dict] = []

    def add(name: str, value: str, why: str) -> None:
        if name.lower() not in have and value:
            out.append({"name": name, "value": value, "why": why})

    if (body or "") and method.upper() not in ("GET", "HEAD"):
        ct = guess_content_type(body)
        if ct:
            if _needs_charset(body) and "charset" not in ct:
                ct = f"{ct};charset=UTF-8"
            add("Content-Type", ct, "body 看着是这个格式；带 charset 是因为里面有中文")

    add("User-Agent", DEFAULT_UA, "有些服务器不认没有 UA 的请求")
    add("Accept", "*/*", "不声明的话个别框架会挑食")
    # **不补 Accept-Encoding / Connection**，虽然 Postman 补。两条都会让
    # "界面上看到的"与"实际发出去的"对不上，而这一页的全部价值就在这句话：
    #   · Connection —— urllib 一律改写成 close，写 keep-alive 是骗人的；
    #   · Accept-Encoding —— 声明了 gzip 但这边不解压，响应体会变成一屏乱码。
    # 而且这两条都在 jmx._DROP_HEADERS 里（JMeter 自己协商），补了也不进脚本。

    host = urllib.parse.urlsplit(url).netloc
    if host:
        out.append({"name": "Host", "value": host, "why": "从网址算出来的，改不了",
                    "computed": True})
    if body:
        n = len(body.encode("utf-8"))
        out.append({"name": "Content-Length", "value": str(n),
                    "why": "按 body 的 UTF-8 字节数算的，改不了", "computed": True})
    return out


def raw_request(method: str, url: str, headers: Dict[str, str], body: str = "") -> str:
    """把这条请求拼成 HTTP 报文原文——**所见即所发**。

    界面上摆这一段，是为了"我到底发出去了什么"当场答得上来。今天排查
    "Postman 能通、JMeter 不通"花掉的时间，全在这个问题上。
    """
    parts = urllib.parse.urlsplit(url)
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    lines = [f"{method.upper()} {target} HTTP/1.1"]
    lines += [f"{k}: {v}" for k, v in headers.items()]
    return "\r\n".join(lines) + "\r\n\r\n" + (body or "")


def merged_headers(method: str, url: str, headers: Optional[Dict[str, str]] = None,
                   body: str = "", auto: bool = True) -> Dict[str, str]:
    """用户填的 + 自动补的，合成最终要发的那一份。"""
    final = dict(headers or {})
    if auto:
        for h in auto_headers(method, url, headers, body):
            final.setdefault(h["name"], h["value"])
    return final


# HTTP 报文的行分隔符。**单独拎出来当常量**：multipart 拼装里它出现十几次，
# 写成字面量既难读，也容易在某一处漏掉一个而让服务器解不出字段
CRLF = "\r\n"


def _build_form(kind: str, fields: List[dict]) -> Tuple[bytes, str, str]:
    """把字段表拼成请求体。返回 (字节, Content-Type, 给界面看的文本)。

    两种，都是被测系统里的常客：

      form       application/x-www-form-urlencoded —— 键值对，最常见的表单
      multipart  multipart/form-data —— 传文件用，字段里 kind='file' 的
                 那几行读磁盘上的文件塞进去

    **给界面看的文本单独返回**：multipart 的报文里有文件的原始字节，直接塞进
    「报文原文」要么满屏乱码、要么把界面撑爆，所以那一段用一行说明顶替（多少
    字节、什么文件），其余原样——**看到的报文仍然是发出去的那个形状**。

    字段上的 `on: false` 跳过，与 Postman 里那个勾选框同义：调试时常要临时
    去掉一两个参数试试，删了再敲回来太笨。
    """
    live = [f for f in (fields or []) if f.get("on", True) and f.get("name")]

    if kind == "form":
        pairs = [(f["name"], str(f.get("value", ""))) for f in live]
        text = urllib.parse.urlencode(pairs)
        return (text.encode("utf-8"),
                "application/x-www-form-urlencoded; charset=UTF-8", text)

    boundary = f"----FileCoreFormBoundary{int(time.time() * 1000):x}"
    out: List[bytes] = []
    shown: List[str] = []
    for f in live:
        name = f["name"]
        head = f'--{boundary}{CRLF}Content-Disposition: form-data; name="{name}"'
        if f.get("kind") == "file" and f.get("path"):
            path = f["path"]
            with open(path, "rb") as fh:
                blob = fh.read()
            ctype = f.get("content_type") or "application/octet-stream"
            head = (f'{head}; filename="{os.path.basename(path)}"{CRLF}'
                    f"Content-Type: {ctype}{CRLF}{CRLF}")
            out.append(head.encode("utf-8"))
            out.append(blob)
            out.append(CRLF.encode("utf-8"))
            shown.append(f"{head}（文件内容 {len(blob)} 字节，未在此显示）{CRLF}")
        else:
            piece = f"{head}{CRLF}{CRLF}{f.get('value', '')}{CRLF}"
            out.append(piece.encode("utf-8"))
            shown.append(piece)
    tail = f"--{boundary}--{CRLF}"
    out.append(tail.encode("utf-8"))
    shown.append(tail)
    return (b"".join(out), f"multipart/form-data; boundary={boundary}",
            "".join(shown))


# ---------------------------------------------------------------- 会话状态

# **跨多次发包保持会话。** 没有它，凡是要登录的接口都调不通：服务器
# Set-Cookie 之后 302 到主页，下一跳不带 cookie 就又被踢回登录页——现象是
# "重定向好像没生效"，而真正断掉的是会话。Postman 也是这么做的（它把这个
# 叫 Cookie Manager，能看能改能删），所以这里同样要**能看见、能清掉**，
# 不然用户遇到"上次登录的身份还在"就更糊涂。
_JAR = http.cookiejar.CookieJar()


def cookies() -> List[dict]:
    """罐子里现在有什么。给界面看的。"""
    return [{"domain": c.domain, "path": c.path, "name": c.name,
             "value": c.value, "secure": bool(c.secure),
             "expires": c.expires} for c in _JAR]


def clear_cookies(domain: str = "") -> int:
    """清 cookie。不给域名就全清。返回清掉几条。"""
    before = len(_JAR)
    if not domain:
        _JAR.clear()
    else:
        for c in list(_JAR):
            if c.domain == domain or c.domain.lstrip(".") == domain.lstrip("."):
                try:
                    _JAR.clear(c.domain, c.path, c.name)
                except KeyError:
                    pass
    return before - len(_JAR)


class _TracingRedirect(urllib.request.HTTPRedirectHandler):
    """跟重定向，但**把每一跳记下来**。

    原先是 urlopen 默认行为：跳了，可界面上一点痕迹都没有，最终落在哪个
    URL 也不告诉你。调接口时"这条请求到底跳了几次、跳去哪了"恰恰是要看的。
    """

    def __init__(self):
        self.hops: List[dict] = []

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.hops.append({"status": code, "from": req.full_url, "to": newurl})
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """不跟重定向，把 3xx 原样交回来。

    **压测更常要这个**：JMeter 里每一跳是独立取样器，自动跟掉会让录出来的
    脚本少几步，跑起来与真实流程对不上。
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def send(method: str, url: str, headers: Optional[Dict[str, str]] = None,
         body: str = "", auto: bool = True, follow: bool = True,
         use_cookies: bool = True, form: Optional[List[dict]] = None,
         body_kind: str = "raw") -> dict:
    """发一条请求，把响应原样带回来。

    三条与 `traffic.replayRequest` 同口径：**不校验上游证书**（被测系统
    自签是常态，这是测试工具不是浏览器）、**不落库**（发包是随手的动作，
    要留下来由用户点「存成录制」）、**超时 30 秒**。

    4xx/5xx 也是结果，照样带回去——调接口时错误响应恰恰是最要看的那个。

    follow=False 时 3xx 原样返回（压测常要这个：JMeter 里每一跳是独立取样器）。
    不管跟不跟，跳过哪几站都记在返回的 `redirects` 里——原先是跳了也不说。
    """
    method = (method or "GET").upper()
    if not urllib.parse.urlsplit(url).scheme:
        return {"ok": False, "error": "网址要带 http:// 或 https://"}

    # 表单/文件：body 由字段拼出来，Content-Type 跟着定（含 multipart 的 boundary）
    data: Optional[bytes] = None
    shown_body = body
    extra_ct = ""
    if body_kind in ("form", "multipart") and form:
        try:
            data, extra_ct, shown_body = _build_form(body_kind, form)
        except OSError as e:
            return {"ok": False, "error": f"读不了要上传的文件：{e}"}
    elif body:
        data = body.encode("utf-8")

    final = merged_headers(method, url, headers, shown_body, auto)
    if extra_ct:
        # 表单的 Content-Type 由拼装决定（multipart 还带 boundary），不能让
        # 自动补头或用户手填的旧值盖掉——盖掉服务器就解不出字段
        final = {k: v for k, v in final.items() if k.lower() != "content-type"}
        final["Content-Type"] = extra_ct
    # Host / Content-Length 由 urllib 自己算，塞进去反而会重复
    send_headers = {k: v for k, v in final.items() if k.lower() not in COMPUTED}

    req = urllib.request.Request(url, method=method, headers=send_headers, data=data)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    tracer = _TracingRedirect()
    handlers: List[urllib.request.BaseHandler] = [
        urllib.request.HTTPSHandler(context=ctx),
        tracer if follow else _NoRedirect(),
    ]
    if use_cookies:
        handlers.append(urllib.request.HTTPCookieProcessor(_JAR))
    opener = urllib.request.build_opener(*handlers)

    t0 = time.time()
    final_url = url
    try:
        with opener.open(req, timeout=TIMEOUT) as resp:
            raw, status, res_headers = resp.read(MAX_BODY), resp.status, dict(resp.headers)
            final_url = resp.geturl()
    except urllib.error.HTTPError as e:
        # follow=False 时 3xx 也从这里出来——那正是我们要原样交回去的东西
        raw, status, res_headers = e.read(MAX_BODY), e.code, dict(e.headers)
        final_url = e.geturl()
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"发不出去：{e}",
                "raw_request": raw_request(method, url, final, shown_body),
                "redirects": tracer.hops,
                "ms": int((time.time() - t0) * 1000)}

    return {
        "ok": True,
        "status": status,
        "headers": res_headers,
        "body": raw.decode("utf-8", errors="replace"),
        "size": len(raw),
        "ms": int((time.time() - t0) * 1000),
        "sent_headers": final,
        "raw_request": raw_request(method, url, final, shown_body),
        # 跳了几站、最后落在哪、这一发之后罐子里有什么——都摆出来，
        # 不让"它到底做了什么"停留在猜
        "redirects": tracer.hops,
        "final_url": final_url,
        "cookies": cookies() if use_cookies else [],
    }


def as_record(method: str, url: str, headers: Dict[str, str], body: str,
              resp: Optional[dict] = None, seq: int = 1) -> dict:
    """把一条手工请求拼成**与录制记录一模一样的形状**。

    这是整个手工发包能接进现有链路的关键：拼成 record 之后，`build_jmx`、
    调试页、变量扫描、挂报告需求全部照常能用——一行都不用为"手工请求"
    另写。字段名照 `store._COLUMNS`。
    """
    parts = urllib.parse.urlsplit(url)
    now = time.time()
    resp = resp or {}
    rec = {
        # build_jmx 按 id 排序与划范围，手工请求用序号顶上即可
        "id": seq,
        "seq": seq,
        "request_id": f"manual-{seq}",
        "resource_type": "xhr",
        "method": (method or "GET").upper(),
        "url": url,
        "url_host": parts.netloc,
        "url_path": parts.path or "/",
        "url_query": parts.query or "",
        "request_headers": dict(headers or {}),
        "post_data": body or "",
        "wall_time": now,
        "ts_request": now,
    }
    if resp.get("ok"):
        rec.update({
            "status": resp.get("status"),
            "response_headers": resp.get("headers") or {},
            "mime_type": (resp.get("headers") or {}).get("Content-Type", ""),
            "duration_ms": resp.get("ms"),
            "body_kind": "inline",
            "body_text": resp.get("body") or "",
        })
    return rec
